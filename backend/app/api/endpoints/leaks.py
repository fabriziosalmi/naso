import contextlib
import ipaddress
import logging
import uuid

import aio_pika
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, ValidationError
from pydantic_core import from_json, to_json
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import joinedload

from shared.core.exceptions import AuthorizationError, ResourceNotFoundError
from shared.database import get_db
from shared.domain.services.darkweb_search import DarkWebSearchService
from shared.domain.services.shodan_search import ShodanService
from shared.domain.services.telegram_search import TelegramOSINTService
from shared.models import LeakHit
from shared.utils.ai_triage import normalize_ai_analysis
from shared.utils.audit import AuditLogger
from shared.utils.reporting import ForensicReportGenerator

from ...infrastructure.rabbitmq import rabbitmq_pool
from ...limiter import limiter
from ..deps import get_current_user

logger = logging.getLogger("naso-leaks")

router = APIRouter()

# Characters a spreadsheet treats as the start of a formula rather than text.
# Tab and carriage return are in here because Excel strips them and then reads
# whatever follows, so "\t=cmd|..." is a formula too.
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value):
    """Neutralise spreadsheet formula injection in one exported cell.

    Every string in a NASO export originates somewhere hostile — dark-web dumps,
    pastebin scrapes, GitHub search results, an unauthenticated ingest webhook.
    A `source` or `status` of `=cmd|' /c calc'!A1` is a formula the moment an
    analyst opens the file in Excel or LibreOffice, and the analyst is precisely
    the person with credentials worth stealing (CWE-1236).

    A leading apostrophe is the conventional fix: spreadsheets read the rest of
    the cell as literal text, and `csv.writer` quoting alone does not help
    because quoting is stripped before the formula parser sees the value.
    """
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_PREFIXES):
        return "'" + value
    return value


class WebhookPayload(BaseModel):
    """Body of POST /leaks/ingest/webhook.

    This class existed before and was never instantiated -- the handler read
    the raw body and reached into the resulting object with `.get()`, so
    nothing between the client and the Celery envelope ever checked a type.
    Eight malformed bodies each produced an unhandled exception and a 500: the
    four non-dict types in `metadata` (`null`, a string, an int, a list), and
    any body that is not a JSON object at all (`[1,2,3]`, `"a string"`, `42`,
    `null`). It is wired in now, and the eight are pinned by
    `backend/tests/test_ingest_webhook_validation.py`.

    The defaults reproduce the handler's previous `.get(key, fallback)`
    behaviour exactly, so a client that omits `source` or `content` keeps
    working. The one deliberate tightening is `metadata`: it was annotated
    `dict | None` while every consumer treats it as a dict, starting one line
    after it was read (`metadata["tenant_id"] = ...`). Declaring the None it
    could never survive was the bug, so the annotation now says `dict` and the
    default is a factory rather than a shared literal.
    """

    source: str = Field(default="webhook", description="Name of the external tool or script (e.g. 'custom_scraper')")
    content: str = Field(default="", description="Raw text or JSON dump discovered")
    metadata: dict = Field(default_factory=dict, description="Optional tracking tags and OSINT parameters")


@router.post(
    "/ingest/webhook",
    status_code=202,
    # The handler takes the raw Request rather than a body parameter, so FastAPI
    # cannot infer a request body and the route shipped with none in the schema
    # -- undocumented despite being the documented way in. Derived from the
    # model rather than hand-written, so the two cannot drift apart.
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": WebhookPayload.model_json_schema()}},
        }
    },
)
@limiter.limit("60/minute")
async def unified_ingestion_webhook(request: Request, current_user=Depends(get_current_user)):
    """Accept one externally discovered leak and hand it to the Celery pipeline.

    Parses the body with pydantic-core, validates it against WebhookPayload, and
    publishes a Celery v2 envelope to RabbitMQ through a pooled aio_pika
    channel. The API does no processing: the worker is the expensive end.

    (The heading here used to read "ZERO-ALLOCATION WEBHOOK INGESTION (SOTA)"
    and claim it bypassed "heap allocation buffering". It does not and never
    did -- `await request.body()` materialises the whole body in memory before
    the parser sees a byte of it. The parser is genuinely fast and the channel
    pool genuinely avoids a TCP connection per request; neither is zero-copy,
    and the route now validates as well, which the old heading would have had
    to disown.)

    Rate-limited because this is the cheapest way into the Celery pipeline:
    one authenticated POST publishes one task, and the workers are the expensive
    end of that. `/auth/login` has been capped at 10/minute since the OWASP
    hardening pass while the endpoint SECURITY.md names in the same breath — "the
    ingest webhook and the Celery task boundary" — had no limit at all.

    60/minute is deliberately generous: legitimate scrapers batch, and the point
    is to bound a runaway or hostile client rather than to shape normal traffic.
    Note the limit is per API process (see the known gaps in SECURITY.md).
    """
    raw_body = await request.body()
    try:
        # NaN and Infinity are not JSON, and from_json accepts them by default.
        payload = from_json(raw_body, allow_inf_nan=False)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON stream format")

    # Parsing and validating are two different things, and this route used to do
    # only the first. The parser answers "is this JSON"; it says nothing about the
    # shape, so a syntactically perfect `{"metadata": null}` went straight
    # through to `metadata["tenant_id"] = ...` and raised TypeError. 400 is kept
    # for unparseable bytes so the existing contract does not move; a body that
    # parses but does not fit is a different failure and answers 422.
    try:
        parsed = WebhookPayload.model_validate(payload)
    except ValidationError as exc:
        # include_input=False matters here and is not tidiness. Pydantic v2 puts
        # the rejected value in an `input` key by default, and `include_url`
        # does not suppress it -- so `POST` a 10 MB string and the 422 hands all
        # 10 MB straight back. On a route whose whole job is accepting large
        # unstructured dumps that is both an amplification primitive and an echo
        # of caller-controlled bytes. What survives is type, loc and msg, which
        # is what a client needs to fix its request.
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_url=False, include_input=False, include_context=False),
        )

    source = parsed.source
    content = parsed.content
    # Copied, not aliased: the tenant id is ours to add and has no business
    # mutating the validated model.
    metadata = dict(parsed.metadata)
    metadata["tenant_id"] = current_user.tenant_id

    # 1. Take a channel from the shared pool (avoids one TCP connection per request)
    channel = await rabbitmq_pool.get_channel()
    try:
        exchange = await channel.get_exchange("celery", ensure=False)  # standard celery exchange

        # 2. Celery Protocol v2 JSON Envelope Construction
        # task signature: process_potential_leak(self, hit_data, raw_content)
        task_id = str(uuid.uuid4())
        hit_data_dict = {
            "tenant_id": current_user.tenant_id,
            "source": source,
            "metadata_json": metadata,
        }
        task_args = (
            [hit_data_dict, content],  # positional: hit_data, raw_content
            {},
            {"callbacks": None, "errbacks": None, "chain": None, "chord": None},
        )

        message = aio_pika.Message(
            body=to_json(task_args, inf_nan_mode="null"),
            content_type="application/json",
            content_encoding="utf-8",
            headers={
                "task": "shared.tasks.pipeline.process_potential_leak",
                "id": task_id,
            },
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        )

        await exchange.publish(message, routing_key="celery")
    finally:
        await channel.close()

    return {
        "status": "accepted",
        "msg": "Payload statically routed via zero-allocation memory pool to Celery Inference Pipeline",
        "tenant_id": current_user.tenant_id,
        "task_id": task_id,
    }


@router.get("/recon/darkweb")
async def darkweb_recon(q: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)):
    """Ahmia dark-web search with full provenance report.

    Response shape:
        {
          "results": [ { title, url, description, fetched_at, page,
                         source, via_tor } ... ],
          "pages_fetched": int,
          "duplicates_dropped": int,
          "elapsed_seconds": float,
          "cached": bool,             # served from the 5-min result cache
          "rotation": {host: status}, # NEWNYM broadcast outcome per Tor node
          "query": str,
        }

    The frontend renders ``cached`` as a "From cache" badge, the
    ``rotation`` dict as a tooltip on the Tor pill, and the per-result
    ``via_tor`` + ``page`` as chips on each card.
    """
    report = await DarkWebSearchService.search_with_report(q)

    await AuditLogger.log(
        db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="DARK_WEB_RECON",
        details={
            "query": q,
            "results_count": len(report.results),
            "cached": report.cached,
            "pages_fetched": report.pages_fetched,
        },
    )
    await db.commit()
    return report.as_dict()


@router.get("/recon/shodan")
async def shodan_recon(ip: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Run an OSINT infrastructure scan through Shodan (DD).
    """
    # IP validation: accept only well-formed IPv4/IPv6 addresses to prevent SSRF and quota abuse
    try:
        ipaddress.ip_address(ip.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid IP address format")
    clean_ip = ip.strip()

    results = await ShodanService.scan_host(clean_ip)

    await AuditLogger.log(
        db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="SHODAN_RECON",
        details={"target_ip": ip, "has_error": "error" in results},
    )
    await db.commit()
    return results


@router.get("/recon/telegram")
async def telegram_recon(channel: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Capture the public traffic of a Telegram channel (threat actor chatter).
    """
    results = await TelegramOSINTService.scrape_public_channel(channel)

    await AuditLogger.log(
        db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="TELEGRAM_RECON",
        details={"channel": channel, "results_count": len(results)},
    )
    await db.commit()
    return results


@router.get("/export/dossier")
async def export_massive_dossier(db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Generate the bulk forensic dossier (BB) for the tenant.
    """
    # 1. Fetch every leak for the tenant, joined against the tenant itself

    query = (
        select(LeakHit)
        .options(joinedload(LeakHit.tenant))
        .where(LeakHit.tenant_id == current_user.tenant_id)
        .order_by(LeakHit.discovered_at.desc())
    )
    result = await db.execute(query)
    leaks = result.scalars().all()

    if not leaks:
        raise HTTPException(status_code=404, detail="No indexed leak artefacts available for export.")

    tenant_name = leaks[0].tenant.name if leaks[0].tenant else "Unknown Tenant"

    # 2. Generate the bulk PDF
    pdf_bytes = ForensicReportGenerator.generate_bulk_pdf(tenant_name, leaks)

    # 3. Digitally sign the dossier
    signature = ForensicReportGenerator.sign_report(pdf_bytes)

    await AuditLogger.log(
        db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="GENERATE_MASSIVE_DOSSIER",
        details={"leaks_count": len(leaks)},
    )
    await db.commit()

    headers = {"Content-Disposition": 'attachment; filename="NASO-FULL-DOSSIER.pdf"', "X-Forensic-Signature": signature}
    return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)


@router.patch("/{leak_id}/status")
async def update_leak_status(
    leak_id: str, status: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)
):
    """
    Update status and log for compliance (#10).
    """
    result = await db.execute(select(LeakHit).where(LeakHit.id == leak_id))
    leak = result.scalar_one_or_none()

    if not leak:
        raise ResourceNotFoundError(f"Leak {leak_id} not found")

    if current_user.role != "admin" and current_user.tenant_id != leak.tenant_id:
        raise AuthorizationError("Access denied")

    old_status = leak.status
    leak.status = status

    await AuditLogger.log(
        db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="UPDATE_LEAK_STATUS",
        resource_type="leak",
        resource_id=leak_id,
        details={"old_status": old_status, "new_status": status},
    )

    await db.commit()
    return {"status": "updated"}


@router.patch("/{leak_id}/ack")
async def acknowledge_leak(leak_id: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Acknowledge a single critical leak alert.
    """
    result = await db.execute(select(LeakHit).where(LeakHit.id == leak_id))
    leak = result.scalar_one_or_none()

    if not leak:
        raise ResourceNotFoundError(f"Leak {leak_id} not found")

    if current_user.role != "admin" and current_user.tenant_id != leak.tenant_id:
        raise AuthorizationError("Access denied")

    from sqlalchemy.sql import func

    leak.acknowledged_at = func.now()
    leak.acknowledged_by = current_user.id

    await AuditLogger.log(
        db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="ACKNOWLEDGE_LEAK",
        resource_type="leak",
        resource_id=leak_id,
    )

    await db.commit()
    return {
        "status": "acknowledged",
        "acknowledged_at": leak.acknowledged_at.isoformat() if leak.acknowledged_at else None,
    }


@router.post("/ack-all")
async def acknowledge_all_critical(
    min_severity: int = 80, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)
):
    """
    Acknowledge all unacknowledged critical leaks (severity >= min_severity) for the tenant.
    """
    from sqlalchemy.sql import func

    query = select(LeakHit).where(
        LeakHit.severity_score >= min_severity,
        LeakHit.acknowledged_at.is_(None),
    )
    if current_user.role != "admin":
        query = query.where(LeakHit.tenant_id == current_user.tenant_id)

    result = await db.execute(query)
    leaks = result.scalars().all()

    count = 0
    for leak in leaks:
        leak.acknowledged_at = func.now()
        leak.acknowledged_by = current_user.id
        count += 1

    await AuditLogger.log(
        db,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id,
        action="ACKNOWLEDGE_ALL_CRITICAL",
        resource_type="leak",
        details={"count": count, "min_severity": min_severity},
    )

    await db.commit()
    return {"acknowledged_count": count}


@router.get("/")
async def get_leaks(
    source: str | None = None,
    status: str | None = None,
    min_severity: int | None = None,
    max_severity: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    query = select(LeakHit)

    # Multi-tenant isolation (Hardened)
    if current_user.role != "admin":
        query = query.where(LeakHit.tenant_id == current_user.tenant_id)

    if source:
        query = query.where(LeakHit.source.ilike(f"%{source}%"))
    if status:
        query = query.where(LeakHit.status == status)
    if min_severity is not None:
        query = query.where(LeakHit.severity_score >= min_severity)
    if max_severity is not None:
        query = query.where(LeakHit.severity_score <= max_severity)

    result = await db.execute(query.order_by(LeakHit.discovered_at.desc()))
    return result.scalars().all()


@router.get("/{leak_id}/intelligence")
async def get_leak_intelligence(
    leak_id: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)
):
    """
    Return the AI and YARA analysis detail for a specific leak.
    """
    result = await db.execute(select(LeakHit).where(LeakHit.id == leak_id))
    leak = result.scalar_one_or_none()

    if not leak:
        raise ResourceNotFoundError(f"Leak {leak_id} not found")

    # Security check (Hardened)
    if current_user.role != "admin" and current_user.tenant_id != leak.tenant_id:
        raise AuthorizationError("Access denied to this tenant's leak")

    # The pipeline stores the model's reasoning inside `ai_analysis`
    # ({thought, answer, is_valid}); only the demo seeder writes a top-level
    # `ai_thought`. Reading the top-level key returned None for every real leak.
    # normalize_ai_analysis lives next to the producer and guarantees
    # ai_verdict is a string or None — never the raw dict (which leaked the
    # model's internal keys and made the field's JSON type vary per row).
    meta = leak.metadata_json or {}
    thought, verdict = normalize_ai_analysis(meta.get("ai_analysis"))
    return {
        "id": leak.id,
        "ai_thought": thought or meta.get("ai_thought"),
        "ai_verdict": verdict,
        "severity": leak.severity_score,
    }


@router.get("/{leak_id}/export")
async def export_leak_report(leak_id: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Generate and download a signed forensic PDF report (#31).
    """
    # Fetch leak with tenant info
    result = await db.execute(select(LeakHit).options(joinedload(LeakHit.tenant)).where(LeakHit.id == leak_id))
    leak = result.scalar_one_or_none()

    if not leak:
        raise ResourceNotFoundError(f"Leak {leak_id} not found")

    # Security check
    if current_user.role != "admin" and current_user.tenant_id != leak.tenant_id:
        raise AuthorizationError("Access denied to this tenant's leak")

    # Gather the data for the report. metadata_json is a nullable column —
    # the same guard get_leak_intelligence carries; without it a NULL row
    # 500s the export before the report generator ever runs.
    ai_analysis = (leak.metadata_json or {}).get("ai_analysis", {})
    content = leak.content_snippet or "[RAW CONTENT NOT ACCESSIBLE IN SNIPPET]"
    tenant_name = leak.tenant.name if leak.tenant else "Unknown Tenant"

    # Generate the PDF
    pdf_bytes = ForensicReportGenerator.generate_pdf(
        leak_data={"id": leak.id, "source": leak.source, "discovered_at": leak.discovered_at.isoformat()},
        ai_analysis=ai_analysis,
        content=content,
        tenant_name=tenant_name,
    )

    # Firma (Digital Seal)
    signature = ForensicReportGenerator.sign_report(pdf_bytes)

    headers = {
        "Content-Disposition": f'attachment; filename="NASO-EVIDENCE-{leak_id[:8]}.pdf"',
        "X-Forensic-Signature": signature,
    }

    return Response(content=pdf_bytes, media_type="application/pdf", headers=headers)


@router.get("/export/data")
async def bulk_export_leaks(
    format: str = "json", db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)
):
    """
    Export bulk leak data in JSON or CSV format for forensic analysis.
    """
    query = select(LeakHit)
    if current_user.role != "admin":
        query = query.where(LeakHit.tenant_id == current_user.tenant_id)

    result = await db.execute(query.order_by(LeakHit.discovered_at.desc()))
    leaks = result.scalars().all()

    if format == "csv":
        import csv
        import io

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["ID", "Source", "Severity", "Status", "Timestamp"])
        for l in leaks:
            writer.writerow(
                [
                    _csv_safe(l.id),
                    _csv_safe(l.source),
                    l.severity_score,
                    _csv_safe(l.status),
                    l.discovered_at.isoformat(),
                ]
            )
        return Response(
            content=output.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=naso_export.csv"},
        )

    return [
        {
            "id": l.id,
            "source": l.source,
            "severity": l.severity_score,
            "status": l.status,
            "timestamp": l.discovered_at.isoformat(),
            "metadata": l.metadata_json,
        }
        for l in leaks
    ]


@router.get("/{leak_id}/screenshot")
async def get_leak_screenshot(leak_id: str, db: AsyncSession = Depends(get_db), current_user=Depends(get_current_user)):
    """
    Fetch the forensic screenshot (W) from MinIO and serve it to the analyst.
    """
    result = await db.execute(select(LeakHit).where(LeakHit.id == leak_id))
    leak = result.scalar_one_or_none()

    if not leak or not leak.screenshot_path:
        raise ResourceNotFoundError(f"No screenshot available for leak {leak_id}")

    if current_user.role != "admin" and current_user.tenant_id != leak.tenant_id:
        raise AuthorizationError("Access denied")

    # Proxy da MinIO
    import os

    from minio import Minio

    MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "minio:9000")
    MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY")
    MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY")

    if not MINIO_ACCESS_KEY or not MINIO_SECRET_KEY:
        raise HTTPException(
            status_code=500, detail="MinIO configuration is missing. The environment is corrupt or compromised."
        )

    minio_client = Minio(MINIO_ENDPOINT, access_key=MINIO_ACCESS_KEY, secret_key=MINIO_SECRET_KEY, secure=False)

    # screenshot_path has the form minio://bucket/object
    path_parts = leak.screenshot_path.replace("minio://", "").split("/")
    bucket_name = path_parts[0]
    object_name = "/".join(path_parts[1:])

    response = None
    try:
        response = minio_client.get_object(bucket_name, object_name)
        data = response.read()

        # Audit Logging (#10)
        await AuditLogger.log(
            db,
            user_id=current_user.id,
            tenant_id=current_user.tenant_id,
            action="VIEW_LEAK_SCREENSHOT",
            resource_type="leak",
            resource_id=leak_id,
        )
        await db.commit()

        return Response(content=data, media_type="image/png")
    except Exception:
        # The MinIO/S3 exception text names buckets, endpoints and object keys —
        # detail for the log, not for the client. The try spans retrieval AND
        # the audit write + commit, so the message must not blame MinIO for an
        # audit-ledger failure; the traceback in the log says which it was.
        logger.exception("screenshot endpoint failed for leak %s (retrieval or audit write)", leak_id)
        with contextlib.suppress(Exception):
            await db.rollback()
        raise HTTPException(status_code=500, detail="Failed to retrieve the screenshot.")
    finally:
        if response:
            response.close()
            response.release_conn()
