"""
Order management API routes:
- Form presentation (GET /order and GET /)
- Order submission & image handling (POST /api/orders)
- Invoice view & print (GET /invoice/{order_code})
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Form, HTTPException, Request, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse

from app.core.config import settings
from app.core.database import insert_order, get_order_by_code, update_order_sync_status
from app.core.logging import get_logger
from app.models.order import Order
from app.services.invoice_generator import save_invoice_file
from app.connectors.google_sheets import get_sheets_sync
from app.connectors.whatsapp_client import get_whatsapp_client

logger = get_logger(__name__)

router = APIRouter(tags=["orders"])


def _notify_owner_task(order: Order, base_url: str) -> None:
    """
    Background worker:
    1. Syncs order to Google Sheets
    2. Sends order card and shoe picture to owner's WhatsApp
    """
    # Determine public base URL for links and sheets
    public_base = settings.BASE_URL if ("localhost" in base_url or "127.0.0.1" in base_url) else base_url

    # Step 1: Google Sheets Sync with full clickable URLs
    try:
        sheets = get_sheets_sync()
        sync_res = sheets.append_order(order, base_url=public_base)
        synced = (sync_res.get("status") == "ok")
    except Exception as e:
        logger.error("sheets_sync_background_failed", error=str(e), order_code=order.order_code)
        synced = False

    update_order_sync_status_sync_call = getattr(settings, "SYNC_DATABASE_URL", None)
    # Update local DB sync status
    from app.core.database import update_order_sync_status_sync
    update_order_sync_status_sync(order.id, synced, order.invoice_path)

    # Step 2: Notify Owner(s) via WhatsApp (Deterministic Outbound - No Agent)
    wa = get_whatsapp_client()
    target_phones = settings.owner_phones
    if not target_phones and settings.OWNER_PHONE_NUMBER:
        target_phones = [settings.normalize_phone(settings.OWNER_PHONE_NUMBER)]

    # Always prioritize public BASE_URL for external links if on localhost
    public_base = settings.BASE_URL if ("localhost" in base_url or "127.0.0.1" in base_url) else base_url
    invoice_url = f"{public_base}/invoice/{order.order_code}"
    raw_photos = [p.strip() for p in (order.shoe_image_path or "").split(",") if p.strip()]
    if raw_photos:
        first_photo = raw_photos[0]
        if first_photo.startswith("http://") or first_photo.startswith("https://"):
            primary_image_url = first_photo
        else:
            primary_image_url = f"{public_base}/{first_photo.lstrip('/')}"
    else:
        primary_image_url = ""

    photo_notice = f"_({len(raw_photos)} shoe photos attached below)_ 👇" if len(raw_photos) > 1 else "_(Shoe photo attached below)_ 👇"

    alert_text = (
        f"🚨 *NEW ORDER RECEIVED!* 🚨\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📦 *Order ID:* {order.order_code}\n"
        f"👤 *Customer:* {order.customer_name}\n"
        f"📞 *Phone:* {order.phone_primary}"
        + (f" (Alt: {order.phone_secondary})" if order.phone_secondary else "") + "\n"
        f"🏙️ *City:* {order.city}\n"
        f"📍 *Address:* {order.full_address}\n"
        f"👟 *Shoe:* {order.shoe_brand_model} (Size: {order.shoe_size})\n"
        f"💵 *Amount:* PKR {order.price:,.0f} ({order.payment_method})\n"
        + (f"📝 *Note:* {order.notes}\n" if order.notes else "") +
        f"━━━━━━━━━━━━━━━━━━\n"
        f"📄 *1-Tap Print Slip:* {invoice_url}\n"
        f"{photo_notice}"
    )

    for owner_phone in target_phones:
        if not owner_phone:
            continue

        # Mode A: If configured to strictly use Meta Message Template (outside 24h window)
        if settings.USE_TEMPLATE_FOR_ALERTS:
            template_res = wa.send_order_alert_template(
                to=owner_phone,
                order_code=order.order_code,
                customer_name=order.customer_name,
                phone=order.phone_primary,
                city=order.city,
                shoe_item=f"{order.shoe_brand_model} ({order.shoe_size})",
                amount=f"PKR {order.price:,.0f}",
                image_url=primary_image_url or None,
                invoice_code=order.order_code,
            )
            logger.info("owner_template_alert_sent", to=owner_phone, status=template_res.get("status"))
            continue

        # Mode B: Standard Free-Form Rich Message (Inside 24h window)
        send_res = wa.send_text(owner_phone, alert_text)

        # Automatic Fallback: If free-form failed because 24-hour window is closed, try template
        if send_res.get("status") == "error":
            err_str = str(send_res.get("error", ""))
            logger.warning("freeform_failed_trying_template", to=owner_phone, error=err_str)
            wa.send_order_alert_template(
                to=owner_phone,
                order_code=order.order_code,
                customer_name=order.customer_name,
                phone=order.phone_primary,
                city=order.city,
                shoe_item=f"{order.shoe_brand_model} ({order.shoe_size})",
                amount=f"PKR {order.price:,.0f}",
                image_url=primary_image_url or None,
                invoice_code=order.order_code,
            )
        else:
            # Dispatch all shoe photos (Cloudinary URL or local binary upload)
            if order.shoe_image_path:
                raw_paths = [p.strip() for p in order.shoe_image_path.split(",") if p.strip()]
                total_imgs = len(raw_paths)
                for idx, single_path in enumerate(raw_paths):
                    if total_imgs > 1:
                        caption = f"👟 Shoe Photo {idx + 1}/{total_imgs} for Order #{order.order_code} - {order.customer_name}"
                    else:
                        caption = f"👟 Shoe for Order #{order.order_code} - {order.customer_name}"

                    if single_path.startswith("http://") or single_path.startswith("https://"):
                        img_res = wa.send_image(owner_phone, single_path, caption=caption)
                        logger.info("owner_alert_image_url_sent", to=owner_phone, img_index=idx + 1, result=img_res)
                    else:
                        filename = Path(single_path).name
                        candidates = [
                            Path("/tmp") / "uploads" / "shoes" / filename,   # Vercel
                            settings.BASE_DIR / "app" / single_path.lstrip("/"),  # local dev
                            settings.UPLOADS_DIR / filename,                  # config fallback
                        ]
                        for disk_path in candidates:
                            if disk_path.exists():
                                wa.send_image_file(owner_phone, str(disk_path), caption=caption)
                                break


@router.get("/", response_class=HTMLResponse)
@router.get("/order", response_class=HTMLResponse)
@router.get("/api/index", response_class=HTMLResponse)
@router.get("/api/index/order", response_class=HTMLResponse)
async def get_order_form():
    """Serve the customer order intake form."""
    form_path = Path(__file__).resolve().parent.parent / "templates" / "order_form.html"
    if not form_path.exists():
        raise HTTPException(status_code=404, detail="Order form template missing")
    return HTMLResponse(content=form_path.read_text(encoding="utf-8"))


@router.post("/api/orders")
async def create_order(
    request: Request,
    background_tasks: BackgroundTasks,
    customer_name: str = Form(...),
    phone_primary: str = Form(...),
    phone_secondary: Optional[str] = Form(""),
    city: str = Form(...),
    area: str = Form(...),
    address: str = Form(...),
    nearest_landmark: Optional[str] = Form(""),
    shoe_brand_model: str = Form(...),
    shoe_size: str = Form(...),
    price: float = Form(...),
    payment_method: str = Form("Cash on Delivery"),
    notes: Optional[str] = Form(""),
    shoe_photo: Optional[UploadFile] = File(None),
    shoe_photos: Optional[list[UploadFile]] = File(None),
):
    """
    Handle order submission:
    - Save compressed shoe image(s) to Cloudinary (or local fallback)
    - Insert record into Turso Cloud / SQLite
    - Generate printable waybill/invoice
    - Schedule Google Sheets sync + Owner WhatsApp notification
    """
    if price is None or price < 0:
        raise HTTPException(status_code=400, detail="Agreed price cannot be negative.")

    # Collect all uploaded photos
    incoming_files: list[UploadFile] = []
    if shoe_photos:
        incoming_files.extend([f for f in shoe_photos if f and f.filename])
    
    # Fallback to single shoe_photo if shoe_photos was not provided
    if not incoming_files and shoe_photo and shoe_photo.filename:
        incoming_files.append(shoe_photo)

    if not incoming_files:
        raise HTTPException(status_code=400, detail="A shoe photo is required.")

    # The form allows a single photo only; ignore any extras
    incoming_files = incoming_files[:1]

    # Reject empty uploads (0-byte file) so an order can never be saved without a real image
    first_bytes = await incoming_files[0].read()
    await incoming_files[0].seek(0)
    if not first_bytes:
        raise HTTPException(status_code=400, detail="The shoe photo is empty. Please upload a valid image.")

    # Ensure directories exist
    os.makedirs(settings.UPLOADS_DIR, exist_ok=True)
    os.makedirs(settings.INVOICES_DIR, exist_ok=True)

    cclient = None
    try:
        from app.connectors.cloudinary_client import get_cloudinary_client
        cclient = get_cloudinary_client()
    except Exception as e:
        logger.error("cloudinary_client_init_error", error=str(e))

    uploaded_urls: list[str] = []
    for idx, photo_file in enumerate(incoming_files):
        unique_suffix = uuid.uuid4().hex[:8]
        ext = Path(photo_file.filename or "photo.jpg").suffix.lower() or ".jpg"
        image_filename = f"shoe_{unique_suffix}_{idx + 1}{ext}"
        image_bytes = await photo_file.read()

        # Step A: Attempt Cloudinary upload (permanent CDN)
        cloudinary_url = None
        if cclient and cclient.is_configured():
            try:
                cloudinary_url = cclient.upload_image_bytes(
                    image_bytes,
                    filename=image_filename,
                    folder="shoes",
                )
                if cloudinary_url:
                    logger.info("order_image_uploaded_to_cloudinary", url=cloudinary_url, file_idx=idx + 1)
            except Exception as e:
                logger.error("cloudinary_upload_in_order_create_failed", error=str(e), file_idx=idx + 1)

        # Step B: Also save local copy if writable (fallback or local preview)
        try:
            image_disk_path = settings.UPLOADS_DIR / image_filename
            with open(image_disk_path, "wb") as f:
                f.write(image_bytes)
            if not cloudinary_url:
                cloudinary_url = f"/static/uploads/shoes/{image_filename}"
        except Exception as e:
            logger.warning("local_uploads_disk_write_warning", error=str(e))

        if cloudinary_url:
            uploaded_urls.append(cloudinary_url)

    final_image_path = ", ".join(uploaded_urls)

    # Clean and cap phone numbers to 11 digits (e.g. 03xxxxxxxxx)
    clean_phone_primary = "".join(filter(str.isdigit, phone_primary or ""))
    if clean_phone_primary.startswith("92") and len(clean_phone_primary) == 12:
        clean_phone_primary = "0" + clean_phone_primary[2:]
    if len(clean_phone_primary) > 11:
        clean_phone_primary = clean_phone_primary[:11]
    if not clean_phone_primary:
        clean_phone_primary = phone_primary.strip()

    clean_phone_secondary = "".join(filter(str.isdigit, phone_secondary or ""))
    if clean_phone_secondary.startswith("92") and len(clean_phone_secondary) == 12:
        clean_phone_secondary = "0" + clean_phone_secondary[2:]
    if len(clean_phone_secondary) > 11:
        clean_phone_secondary = clean_phone_secondary[:11]

    # Insert order in Turso Cloud / SQLite
    order_data = {
        "customer_name": customer_name.strip(),
        "phone_primary": clean_phone_primary,
        "phone_secondary": clean_phone_secondary,
        "city": city.strip(),
        "area": area.strip(),
        "address": address.strip(),
        "nearest_landmark": (nearest_landmark or "").strip(),
        "shoe_brand_model": shoe_brand_model.strip(),
        "shoe_size": shoe_size.strip(),
        "price": price,
        "payment_method": payment_method.strip(),
        "notes": (notes or "").strip(),
        "shoe_image_path": final_image_path,
        "status": "Pending",
        "sheets_synced": False,
    }

    order = await insert_order(order_data)

    # Generate thermal invoice HTML
    invoice_rel_path = save_invoice_file(order)
    order.invoice_path = invoice_rel_path

    # Determine base URL for links
    host_header = request.headers.get("host") or f"{settings.HOST}:{settings.PORT}"
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    current_base_url = f"{scheme}://{host_header}" if host_header else settings.BASE_URL

    # Dispatch Google Sheets sync & WhatsApp notification in background
    background_tasks.add_task(_notify_owner_task, order, current_base_url)

    logger.info("order_created_successfully", order_code=order.order_code, customer=order.customer_name)

    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "message": "Order created successfully",
            "order": order.model_dump(),
        },
    )


@router.get("/invoice/{order_code}", response_class=HTMLResponse)
@router.get("/api/index/invoice/{order_code}", response_class=HTMLResponse)
async def view_invoice(order_code: str, batch: Optional[str] = None):
    """
    View and print modern dispatch slip.
    Features in-page Batch Printing: owner can click 'Batch Printing' to select up to 4 invoices
    to print together in a 2x2 grid on a single A4 page.
    """
    order = await get_order_by_code(order_code)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    from app.core.database import get_recent_orders, get_orders_by_codes
    from app.services.invoice_generator import generate_single_invoice_page

    recent = await get_recent_orders(limit=40)

    batch_orders = None
    if batch:
        code_list = [c.strip() for c in batch.split(",") if c.strip()][:4]
        batch_orders = await get_orders_by_codes(code_list)

    return HTMLResponse(
        content=generate_single_invoice_page(order, other_orders=recent, batch_orders=batch_orders)
    )


@router.get("/invoices", response_class=HTMLResponse)
@router.get("/invoices/batch", response_class=HTMLResponse)
@router.get("/invoices/print", response_class=HTMLResponse)
@router.get("/api/index/invoices", response_class=HTMLResponse)
@router.get("/api/index/invoices/batch", response_class=HTMLResponse)
@router.get("/api/index/invoices/print", response_class=HTMLResponse)
async def view_batch_invoices(
    codes: Optional[str] = None,
    limit: int = 24,
):
    """
    Batch print multiple dispatch slips packed 4-per-page (2x2 grid) on A4 paper.
    Supports:
    - ?codes=TS-1001,TS-1002,TS-1003,TS-1004 (explicit order codes)
    - Defaults to recent orders with an interactive checkbox selector for warehouse packers.
    """
    from app.services.invoice_generator import generate_batch_invoices_page
    from app.core.database import get_orders_by_codes, get_recent_orders

    if codes:
        code_list = [c.strip() for c in codes.split(",") if c.strip()]
        orders = await get_orders_by_codes(code_list)
    else:
        orders = await get_recent_orders(limit=limit)

    return HTMLResponse(content=generate_batch_invoices_page(orders))


@router.get("/static/uploads/shoes/{filename}")
@router.get("/api/index/static/uploads/shoes/{filename}")
async def view_shoe_photo(filename: str):
    """Serve uploaded shoe photos when clicked in Google Sheets or browser."""
    candidates = [
        settings.UPLOADS_DIR / filename,
        Path("/tmp") / "uploads" / "shoes" / filename,
        settings.BASE_DIR / "app" / "static" / "uploads" / "shoes" / filename,
    ]
    for p in candidates:
        if p.exists():
            return FileResponse(str(p), media_type="image/jpeg")
    raise HTTPException(status_code=404, detail="Shoe image not found")


@router.post("/api/maintenance/shrink")
@router.get("/api/maintenance/shrink")
@router.post("/api/index/maintenance/shrink")
@router.get("/api/index/maintenance/shrink")
async def shrink_archival_files(
    days: int = 90,
    dry_run: bool = False,
    max_dimension: int = 160,
    quality: int = 50,
):
    """
    Archival maintenance route (Option 3):
    Checks all shoe photos and HTML invoices created > `days` ago (default 90 days = 3 months)
    and reduces their sizes:
    1. Images are converted to lightweight micro-thumbnails (saving ~90-98% disk space).
    2. Invoices are minified and streamlined (saving ~50% disk space).
    
    Parameters:
    - days: Age threshold in days (default: 90 = 3 months). Pass days=0 to shrink all existing files.
    - dry_run: If True, previews what would be shrunk and calculates savings without modifying disk.
    - max_dimension: Max width/height for thumbnail images (default: 160px).
    - quality: JPEG quality for shrunk images (default: 50).
    """
    import asyncio
    from app.services.archival import shrink_old_records

    result = await asyncio.to_thread(
        shrink_old_records,
        days=days,
        dry_run=dry_run,
        max_dimension=max_dimension,
        quality=quality,
    )
    return JSONResponse(status_code=200, content=result)

