import asyncio
import email
from email.header import decode_header
import imaplib
import json
import logging
import os
import re
import ssl
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

from PIL import Image

from harvester.config import settings, INBOX_ATTACHMENTS_DIR, INBOX_INGESTED_DIR, SNAPSHOTS_DIR, DATA_DIR
from harvester.news.pdf_parser import pdf_news_parser, detect_script_language, get_rapid_ocr, get_pytesseract
from harvester.news.service import news_service
from harvester.translation.llm_translator import llm_translator
from harvester.news.alerts_service import alerts_service

logger = logging.getLogger(__name__)


def _get_ssl_context() -> ssl.SSLContext:
    """Returns an SSL context configured to connect reliably without Windows certificate verification failures."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def decode_mime_header(header_value: Optional[str]) -> str:
    """Decodes MIME encoded subject or header values."""
    if not header_value:
        return ""
    decoded_parts = []
    for part, encoding in decode_header(header_value):
        if isinstance(part, bytes):
            try:
                decoded_parts.append(part.decode(encoding or "utf-8", errors="replace"))
            except Exception:
                decoded_parts.append(part.decode("latin1", errors="replace"))
        else:
            decoded_parts.append(str(part))
    return "".join(decoded_parts)


class EmailInboxMonitor:
    """
    Automated inbox monitoring and rule-based newspaper clipping extraction service.
    Rules:
      - If Sender matches configured senders (e.g. bureau, operator, internal email)
      - OR Subject contains newspaper keywords (clipping, newspaper, epaper, alert, etc.)
      - OR Message contains newspaper clipping attachment (.pdf, .png, .jpg, etc.)
    Actions:
      - Download attachment (.pdf, .png, .jpg, .jpeg, .webp, .tiff)
      - OCR text recognition (RapidOCR + Tesseract fallback)
      - Regional language detection & auto-translation to English
      - Categorization (Sports, Business, Economic, Political, Crises & Disasters)
      - Push to main news pipeline & history
    """

    def __init__(self):
        self.imap_host = settings.imap_host
        self.imap_port = settings.imap_port
        self.imap_user = settings.imap_user
        self.imap_password = settings.imap_password

        # Seed with configured rules plus standard newspaper keywords
        raw_senders = [s.lower() for s in settings.email_monitor_sender_rules]
        extra_senders = [
            "cuttygreenscreen@gmail.com",
            "cuttyknowledge2006@gmail.com",
            "bureau@chennai.com",
        ]
        self.sender_rules = list(dict.fromkeys(raw_senders + extra_senders))

        raw_keywords = [k.lower() for k in settings.email_monitor_subject_keywords]
        extra_keywords = [
            "clipping", "newspaper", "epaper", "alert", "edition", "news",
            "sangbad", "pratidin", "marathi", "divya", "express", "hindu", "bhaskar", "lokmat", "patrika"
        ]
        self.subject_keywords = list(dict.fromkeys(raw_keywords + extra_keywords))

        self.history_file = DATA_DIR / "inbox_history.json"
        self.last_check_time: Optional[str] = None
        self._load_history()

    def _load_history(self) -> List[Dict[str, Any]]:
        """Loads processed clippings history from disk."""
        if self.history_file.exists():
            try:
                with open(self.history_file, "r", encoding="utf-8") as f:
                    self.history = json.load(f)
                    return self.history
            except Exception as e:
                logger.error(f"Error loading inbox history: {e}")
        self.history = []
        return self.history

    def _save_history(self):
        """Saves processed clippings history to disk."""
        try:
            with open(self.history_file, "w", encoding="utf-8") as f:
                json.dump(self.history, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f"Error saving inbox history: {e}")

    def test_imap_connection(self) -> Dict[str, Any]:
        """
        Tests Gmail IMAP SSL connection and authentication with latency tracking.
        """
        try:
            start_time = datetime.now()
            with imaplib.IMAP4_SSL(self.imap_host, self.imap_port, ssl_context=_get_ssl_context(), timeout=30) as mail:
                mail.login(self.imap_user, self.imap_password)
                mail.select("INBOX", readonly=True)
                status, data = mail.search(None, "ALL")
                total_msgs = len(data[0].split()) if status == "OK" and data[0] else 0
            latency_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            return {
                "success": True,
                "status": "connected",
                "host": self.imap_host,
                "port": self.imap_port,
                "user": self.imap_user,
                "total_messages": total_msgs,
                "latency_ms": latency_ms,
                "error": None,
                "checked_at": datetime.now().isoformat(),
            }
        except Exception as e:
            logger.error(f"IMAP diagnostic test failed: {e}")
            return {
                "success": False,
                "status": "failed",
                "host": self.imap_host,
                "port": self.imap_port,
                "user": self.imap_user,
                "total_messages": 0,
                "latency_ms": None,
                "error": str(e),
                "checked_at": datetime.now().isoformat(),
            }

    def matches_rule(self, sender: str, subject: str, has_clipping_attachment: bool = False) -> Tuple[bool, str]:
        """
        Evaluates whether an incoming email matches extraction rules:
        - If it carries a PDF or image newspaper clipping attachment
        - OR Sender matches configured senders
        - OR Subject contains clipping / newspaper keywords
        """
        if has_clipping_attachment:
            return True, "Attachment match: Newspaper PDF or clipping image detected"

        sender_lower = (sender or "").lower()
        subject_lower = (subject or "").lower()

        # Check sender rule
        for rule in self.sender_rules:
            if rule in sender_lower:
                return True, f"Sender match: '{rule}' in '{sender}'"

        # Check subject rule
        for kw in self.subject_keywords:
            if kw in subject_lower:
                return True, f"Subject keyword match: '{kw}' in '{subject}'"

        return False, "No rule matched"

    async def process_attachment_file(
        self,
        file_path: Path,
        email_metadata: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """
        Processes downloaded attachment:
        - Runs OCR if PDF or image
        - Segments text into stories
        - Detects regional language & translates to English
        - Classifies news category
        """
        file_ext = file_path.suffix.lower()
        extracted_articles = []

        if file_ext == ".pdf":
            # Process via NewspaperPDFParser with efficiency cap for inbox clippings (e.g. max 6 broadsheet pages)
            logger.info(f"Running high-efficiency PDF OCR & story segmentation on {file_path.name}")
            parse_res = await pdf_news_parser.parse_and_process_pdf(
                file_path=file_path,
                source_name=email_metadata.get("subject") or "Inbox Clipping PDF",
                max_pages=6
            )
            extracted_articles = parse_res.get("categories", {}).get("all", [])

        elif file_ext in [".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"]:
            # Process via High-Resolution Dual-Engine Image OCR with Snapshot Persistence
            logger.info(f"Running dual-engine OCR on image clipping: {file_path.name}")
            import hashlib
            doc_id = hashlib.md5(f"{file_path.name}_{file_path.stat().st_mtime}".encode()).hexdigest()[:12]
            doc_dir = SNAPSHOTS_DIR / doc_id
            doc_dir.mkdir(parents=True, exist_ok=True)
            snapshot_path = doc_dir / "page_001.jpg"

            # Copy image to snapshots
            img = None
            try:
                img = Image.open(file_path).convert("RGB")
                img.save(snapshot_path, "JPEG", quality=90)
            except Exception as e:
                logger.warning(f"Error copying snapshot for image {file_path}: {e}")

            snapshot_url = f"/api/snapshots/{doc_id}/1"
            ocr_text = ""
            ocr_conf = 0.95

            # Execute run_ocr_on_image (supports all 12 Indic regional languages + FastOCR ONNX)
            try:
                from harvester.news.pdf_parser import run_ocr_on_image
                ocr_text, ocr_conf, _ = run_ocr_on_image(file_path, pil_img=img)
            except Exception as e:
                logger.warning(f"Dual-engine OCR error on {file_path}: {e}")

            # Fallback to direct Tesseract with local tessdata config if empty
            if not ocr_text or not ocr_text.strip():
                try:
                    from harvester.news.pdf_parser import get_tessdata_config
                    ocr_text = get_pytesseract().image_to_string(
                        img,
                        lang="hin+mar+ben+tam+tel+kan+mal+guj+pan+urd+eng",
                        config=get_tessdata_config(psm=3)
                    ).strip()
                except Exception as te:
                    logger.debug(f"Direct multilingual Tesseract fallback note: {te}")

            # Noise & mojibake filtering
            if ocr_text and ocr_text.strip():
                clean_lines = []
                for line in ocr_text.splitlines():
                    cln = line.strip()
                    if not cln:
                        continue
                    alpha_chars = sum(1 for c in cln if c.isalpha())
                    if len(cln) > 5 and alpha_chars == 0:
                        continue
                    clean_lines.append(cln)
                if clean_lines:
                    ocr_text = "\n".join(clean_lines).strip()

            if not ocr_text.strip():
                ocr_text = f"Clipping from {email_metadata.get('sender')} - Image attachment {file_path.name}"

            # Story segmentation
            segmented = pdf_news_parser.segment_text_into_stories([(1, ocr_text)])
            if not segmented:
                segmented = [{
                    "id": f"clip_{file_path.stem[:8]}",
                    "source_id": "inbox_clipping",
                    "source_name": email_metadata.get("sender", "Inbox Clipping"),
                    "category": "all",
                    "title": file_path.stem.replace("_", " ").title(),
                    "link": f"/data/inbox_attachments/{file_path.name}",
                    "snippet": ocr_text[:300].strip(),
                    "published_at": email_metadata.get("date") or "Today",
                    "author": email_metadata.get("sender") or "Bureau",
                    "original_title": None,
                    "original_language": None,
                    "is_translated": False,
                    "ocr_raw_text": ocr_text,
                    "ocr_confidence": ocr_conf,
                    "page_snapshot_url": snapshot_url,
                    "page_number": 1,
                }]

            # Detect language and translate using LLM with Named Entity Preservation
            for story in segmented:
                category = pdf_news_parser.classify_category(story["title"], story.get("snippet", ""))
                story["category"] = category
                story["link"] = f"/data/inbox_attachments/{file_path.name}"
                story["author"] = email_metadata.get("sender") or "Bureau Correspondent"
                story["published_at"] = email_metadata.get("date") or datetime.now().strftime("%Y-%m-%d %H:%M")
                story["ocr_raw_text"] = story.get("ocr_raw_text") or ocr_text
                story["ocr_confidence"] = ocr_conf
                story["page_snapshot_url"] = snapshot_url
                story["page_number"] = 1
                story["preserved_entities"] = []
                story["translation_confidence"] = 1.0
                story["needs_review"] = False

                # Language detection and LLM translation
                lang_code, lang_name = detect_script_language(story["title"] + " " + story.get("snippet", ""))
                if lang_code != "auto":
                    story["original_title"] = story["title"]
                    story["original_language"] = lang_name
                    tr_title = await llm_translator.translate(story["title"], source_lang=lang_code)
                    story["title"] = tr_title.translated_text
                    story["translation_confidence"] = tr_title.confidence_score
                    story["needs_review"] = tr_title.needs_review
                    story["preserved_entities"] = list(set(tr_title.preserved_entities))

                    if story.get("snippet"):
                        tr_snip = await llm_translator.translate(story["snippet"], source_lang=lang_code)
                        story["snippet"] = tr_snip.translated_text
                        for ent in tr_snip.preserved_entities:
                            if ent not in story["preserved_entities"]:
                                story["preserved_entities"].append(ent)
                    story["is_translated"] = True

                extracted_articles.append(story)

        return extracted_articles

    def register_clipping_in_pipeline(
        self,
        email_metadata: Dict[str, Any],
        attachment_file: Path,
        rule_reason: str,
        articles: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Pushes processed clipping record into the main harvester pipeline and history store.
        """
        clipping_id = f"clip_{int(datetime.now().timestamp())}_{attachment_file.stem[:8]}"
        record = {
            "id": clipping_id,
            "ingested_at": datetime.now().isoformat(),
            "sender": email_metadata.get("sender", ""),
            "subject": email_metadata.get("subject", ""),
            "date": email_metadata.get("date", ""),
            "rule_matched": rule_reason,
            "attachment_filename": attachment_file.name,
            "attachment_path": str(attachment_file),
            "attachment_url": f"/data/inbox_attachments/{attachment_file.name}",
            "articles_count": len(articles),
            "articles": articles,
            "categories": list(set(a.get("category", "all") for a in articles)),
            "translated_count": sum(1 for a in articles if a.get("is_translated")),
        }

        # Add to beginning of history list
        self.history.insert(0, record)
        self._save_history()

        # Generate critical alerts for high-priority stories
        try:
            alerts_service.evaluate_and_generate_alerts(articles, source_name=email_metadata.get("sender", "Inbox Clipping"))
        except Exception as e:
            logger.warning(f"Could not generate alerts for clipping: {e}")

        logger.info(f"Registered clipping {clipping_id} with {len(articles)} stories in pipeline!")
        return record

    async def check_inbox(self, limit: int = 15) -> Dict[str, Any]:
        """
        Connects via IMAP SSL to the monitored inbox, inspects messages against rules,
        downloads attachments, executes OCR + translation, and pushes to pipeline.
        """
        self.last_check_time = datetime.now().isoformat()
        checked_emails = 0
        matched_emails = 0
        ingested_clippings = []

        logger.info(f"Connecting to IMAP {self.imap_host}:{self.imap_port} for inbox monitoring...")

        ingested_ids = {str(h.get("email_metadata", {}).get("message_id")) for h in self.history if h.get("email_metadata")}
        ingested_subjects = {h.get("subject", "").lower() for h in self.history if h.get("subject")}

        def _scan_and_fetch():
            matching_items = []
            with imaplib.IMAP4_SSL(self.imap_host, self.imap_port, ssl_context=_get_ssl_context(), timeout=35) as mail:
                mail.login(self.imap_user, self.imap_password)
                mail.select("INBOX", readonly=True)

                typ, data = mail.search(None, "ALL")
                if typ != "OK" or not data[0]:
                    return 0, []

                msg_ids = data[0].split()
                recent_ids = msg_ids[-limit:]
                total_checked = len(recent_ids)

                for mid in reversed(recent_ids):
                    mid_str = mid.decode()
                    st, d = mail.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)] BODYSTRUCTURE)")
                    if st != "OK" or not d:
                        continue

                    header_raw = ""
                    struct_str = ""
                    for item in d:
                        if isinstance(item, tuple):
                            header_raw = item[1].decode("utf-8", errors="replace")
                            if len(item) > 0 and isinstance(item[0], bytes):
                                struct_str += " " + item[0].decode("utf-8", errors="replace")
                        elif isinstance(item, bytes):
                            struct_str += " " + item.decode("utf-8", errors="replace")

                    h_msg = email.message_from_string(header_raw)
                    sender = decode_mime_header(h_msg.get("From"))
                    subject = decode_mime_header(h_msg.get("Subject"))
                    date_str = decode_mime_header(h_msg.get("Date"))

                    has_pdf = ".pdf" in struct_str.lower()
                    has_img = any(ext in struct_str.lower() for ext in [".png", ".jpg", ".jpeg", ".webp", ".tiff"])
                    has_clipping = has_pdf or has_img

                    is_match, reason = self.matches_rule(sender, subject, has_clipping_attachment=has_clipping)
                    is_already_ingested = (mid_str in ingested_ids) or (subject.lower() in ingested_subjects and subject.strip() != "")

                    if is_match and not is_already_ingested:
                        # Fetch full RFC822 for this matching message
                        typ_f, msg_data = mail.fetch(mid, "(RFC822)")
                        if typ_f == "OK" and msg_data:
                            raw_email = msg_data[0][1]
                            msg = email.message_from_bytes(raw_email)
                            matching_items.append((mid_str, sender, subject, date_str, reason, msg))

            return total_checked, matching_items

        loop = asyncio.get_event_loop()
        try:
            checked_emails, matching_items = await loop.run_in_executor(None, _scan_and_fetch)
        except Exception as e:
            logger.error(f"IMAP connection or search failed: {e}")
            return {
                "success": False,
                "error": str(e),
                "last_check": self.last_check_time,
                "checked_count": 0,
                "matched_count": 0,
                "ingested_count": 0,
                "clippings": [],
            }

        matched_emails = len(matching_items)

        # Process each matched message
        for mid, sender, subject, date_str, reason, msg in matching_items:
            logger.info(f"Processing matched email [{mid}]: {subject[:50]} (Reason: {reason})")
            email_meta = {
                "message_id": mid,
                "sender": sender,
                "subject": subject,
                "date": date_str,
            }

            # Extract attachments
            has_attachment_saved = False
            for part in msg.walk():
                filename = part.get_filename()
                if filename:
                    decoded_filename = decode_mime_header(filename)
                    ext = Path(decoded_filename).suffix.lower()

                    if ext in [".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"]:
                        safe_filename = f"{mid}_{Path(decoded_filename).stem}{ext}"
                        target_path = INBOX_ATTACHMENTS_DIR / safe_filename

                        payload = part.get_payload(decode=True)
                        if payload:
                            with open(target_path, "wb") as f:
                                f.write(payload)

                            logger.info(f"Downloaded attachment: {safe_filename} ({len(payload)} bytes)")
                            articles = await self.process_attachment_file(target_path, email_meta)
                            clipping_record = self.register_clipping_in_pipeline(
                                email_metadata=email_meta,
                                attachment_file=target_path,
                                rule_reason=reason,
                                articles=articles
                            )
                            ingested_clippings.append(clipping_record)
                            has_attachment_saved = True

            # If no file attachment, fallback to body text if matched by rule
            if not has_attachment_saved:
                body_text = ""
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        p = part.get_payload(decode=True)
                        if p:
                            try:
                                body_text = p.decode("utf-8", errors="replace").strip()
                            except Exception:
                                body_text = p.decode("latin1", errors="replace").strip()
                            break

                if body_text:
                    txt_filename = f"{mid}_email_body.txt"
                    target_path = INBOX_ATTACHMENTS_DIR / txt_filename
                    with open(target_path, "w", encoding="utf-8") as f:
                        f.write(body_text)

                    articles = [{
                        "id": f"email_{mid}",
                        "source_id": "inbox_email",
                        "source_name": sender,
                        "category": pdf_news_parser.classify_category(subject, body_text),
                        "title": subject or "Newspaper Clipping Text",
                        "link": f"#email-{mid}",
                        "snippet": body_text[:400],
                        "published_at": date_str or "Today",
                        "author": sender,
                        "ocr_raw_text": body_text,
                        "ocr_confidence": 1.0,
                        "translation_confidence": 1.0,
                        "needs_review": False,
                        "preserved_entities": [],
                        "page_number": 1,
                        "page_snapshot_url": None,
                        "audit_status": "verified"
                    }]

                    clipping_record = self.register_clipping_in_pipeline(
                        email_metadata=email_meta,
                        attachment_file=target_path,
                        rule_reason=reason,
                        articles=articles
                    )
                    ingested_clippings.append(clipping_record)

        return {
            "success": True,
            "last_check": self.last_check_time,
            "checked_count": checked_emails,
            "matched_count": matched_emails,
            "ingested_count": len(ingested_clippings),
            "clippings": ingested_clippings,
        }

    async def fetch_real_inbox_messages(self, limit: int = 35) -> Dict[str, Any]:
        """
        Connects via IMAP SSL and fetches real incoming emails and attachment metadata
        directly from Gmail INBOX using fast header & bodystructure peek.
        """
        def _fetch_sync():
            with imaplib.IMAP4_SSL(self.imap_host, self.imap_port, ssl_context=_get_ssl_context(), timeout=35) as mail:
                mail.login(self.imap_user, self.imap_password)
                mail.select("INBOX", readonly=True)
                typ, data = mail.search(None, "ALL")
                if typ != "OK" or not data[0]:
                    return 0, []

                msg_ids = data[0].split()
                total_inbox = len(msg_ids)
                recent_ids = msg_ids[-limit:]

                messages = []
                ingested_ids = {str(h.get("email_metadata", {}).get("message_id")) for h in self.history if h.get("email_metadata")}
                ingested_subjects = {h.get("subject", "").lower() for h in self.history if h.get("subject")}

                for mid in reversed(recent_ids):
                    mid_str = mid.decode()
                    st, d = mail.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)] BODYSTRUCTURE)")
                    if st != "OK" or not d:
                        continue

                    header_raw = ""
                    struct_str = ""
                    for item in d:
                        if isinstance(item, tuple):
                            header_raw = item[1].decode("utf-8", errors="replace")
                            if len(item) > 0 and isinstance(item[0], bytes):
                                struct_str += " " + item[0].decode("utf-8", errors="replace")
                        elif isinstance(item, bytes):
                            struct_str += " " + item.decode("utf-8", errors="replace")

                    h_msg = email.message_from_string(header_raw)
                    sender = decode_mime_header(h_msg.get("From"))
                    subject = decode_mime_header(h_msg.get("Subject"))
                    date_str = decode_mime_header(h_msg.get("Date"))

                    attachments = []
                    # Find filenames in BODYSTRUCTURE
                    found_filenames = re.findall(r'\"(?:filename|name)\"\s+\"([^\"]+)\"', struct_str, re.IGNORECASE)
                    for fn in set(found_filenames):
                        decoded_fn = decode_mime_header(fn)
                        ext = Path(decoded_fn).suffix.lower()
                        is_clipping = ext in [".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"]
                        attachments.append({
                            "filename": decoded_fn,
                            "ext": ext,
                            "size_bytes": 0,
                            "is_clipping": is_clipping
                        })

                    has_pdf = ".pdf" in struct_str.lower()
                    has_img = any(ext in struct_str.lower() for ext in [".png", ".jpg", ".jpeg", ".webp", ".tiff"])
                    has_clipping = has_pdf or has_img or any(a["is_clipping"] for a in attachments)

                    if not attachments and has_pdf:
                        attachments.append({
                            "filename": "Newspaper_Clipping.pdf",
                            "ext": ".pdf",
                            "size_bytes": 0,
                            "is_clipping": True
                        })
                    elif not attachments and has_img:
                        attachments.append({
                            "filename": "Newspaper_Clipping.jpg",
                            "ext": ".jpg",
                            "size_bytes": 0,
                            "is_clipping": True
                        })

                    is_match, reason = self.matches_rule(sender, subject, has_clipping_attachment=has_clipping)
                    is_ingested = (mid_str in ingested_ids) or (subject.lower() in ingested_subjects and subject.strip() != "")

                    # Find matching count in history if ingested
                    ingested_count = 0
                    if is_ingested:
                        matched_rec = next((h for h in self.history if str(h.get("email_metadata", {}).get("message_id")) == mid_str or h.get("subject", "").lower() == subject.lower()), None)
                        if matched_rec:
                            ingested_count = matched_rec.get("articles_count", 0)

                    messages.append({
                        "id": mid_str,
                        "sender": sender,
                        "subject": subject,
                        "date": date_str,
                        "has_attachments": len(attachments) > 0,
                        "attachments": attachments,
                        "has_clipping_attachment": has_clipping,
                        "snippet": f"Inbox email from {sender}",
                        "is_rule_matched": is_match,
                        "rule_reason": reason,
                        "is_ingested": is_ingested,
                        "ingested_articles_count": ingested_count,
                    })

                return total_inbox, messages

        loop = asyncio.get_event_loop()
        try:
            total_count, msgs = await loop.run_in_executor(None, _fetch_sync)
            return {
                "success": True,
                "account": self.imap_user,
                "host": self.imap_host,
                "total_inbox": total_count,
                "fetched_count": len(msgs),
                "messages": msgs,
                "last_check": datetime.now().isoformat(),
            }
        except Exception as e:
            logger.error(f"Failed to fetch live inbox messages: {e}")
            return {
                "success": False,
                "error": str(e),
                "account": self.imap_user,
                "total_inbox": 0,
                "messages": [],
            }

    async def ingest_email_by_id(self, message_id: str) -> Dict[str, Any]:
        """
        Directly fetches a specific email from the real inbox by its IMAP message ID,
        downloads clipping attachments (or text), executes OCR, translation, and pushes to pipeline.
        """
        def _fetch_single():
            with imaplib.IMAP4_SSL(self.imap_host, self.imap_port, ssl_context=_get_ssl_context(), timeout=45) as mail:
                mail.login(self.imap_user, self.imap_password)
                mail.select("INBOX", readonly=True)
                typ_f, msg_data = mail.fetch(message_id.encode(), "(RFC822)")
                if typ_f != "OK" or not msg_data:
                    raise ValueError(f"Message ID {message_id} not found in INBOX")
                return email.message_from_bytes(msg_data[0][1])

        loop = asyncio.get_event_loop()
        msg = await loop.run_in_executor(None, _fetch_single)

        sender = decode_mime_header(msg.get("From"))
        subject = decode_mime_header(msg.get("Subject"))
        date_str = decode_mime_header(msg.get("Date"))

        is_match, reason = self.matches_rule(sender, subject)
        if not is_match:
            reason = f"Manual Ingestion from Inbox: {sender}"

        email_meta = {
            "message_id": message_id,
            "sender": sender,
            "subject": subject,
            "date": date_str,
        }

        ingested_records = []

        # Extract attachments
        for part in msg.walk():
            filename = part.get_filename()
            if filename:
                decoded_fn = decode_mime_header(filename)
                ext = Path(decoded_fn).suffix.lower()
                if ext in [".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"]:
                    safe_filename = f"{message_id}_{Path(decoded_fn).stem}{ext}"
                    target_path = INBOX_ATTACHMENTS_DIR / safe_filename
                    payload = part.get_payload(decode=True)
                    if payload:
                        with open(target_path, "wb") as f:
                            f.write(payload)

                        articles = await self.process_attachment_file(target_path, email_meta)
                        record = self.register_clipping_in_pipeline(
                            email_metadata=email_meta,
                            attachment_file=target_path,
                            rule_reason=reason,
                            articles=articles
                        )
                        ingested_records.append(record)

        # Fallback to email body text if no clipping attachment
        if not ingested_records:
            body_text = ""
            for part in msg.walk():
                if part.get_content_type() == "text/plain":
                    p = part.get_payload(decode=True)
                    if p:
                        try:
                            body_text = p.decode("utf-8", errors="replace").strip()
                        except Exception:
                            body_text = p.decode("latin1", errors="replace").strip()
                        break

            if body_text:
                txt_filename = f"{message_id}_email_body.txt"
                target_path = INBOX_ATTACHMENTS_DIR / txt_filename
                with open(target_path, "w", encoding="utf-8") as f:
                    f.write(body_text)

                articles = [{
                    "id": f"email_{message_id}",
                    "source_id": "inbox_email",
                    "source_name": sender,
                    "category": pdf_news_parser.classify_category(subject, body_text),
                    "title": subject,
                    "link": f"#email-{message_id}",
                    "snippet": body_text[:400],
                    "published_at": date_str or "Today",
                    "author": sender,
                    "ocr_raw_text": body_text,
                    "ocr_confidence": 1.0,
                    "translation_confidence": 1.0,
                    "needs_review": False,
                    "preserved_entities": [],
                    "page_number": 1,
                    "page_snapshot_url": None,
                    "audit_status": "verified"
                }]

                record = self.register_clipping_in_pipeline(
                    email_metadata=email_meta,
                    attachment_file=target_path,
                    rule_reason=f"Direct Email Text Ingestion: {sender}",
                    articles=articles
                )
                ingested_records.append(record)

        if not ingested_records:
            raise ValueError(f"No extractable attachments or text body found in message {message_id}")

        return ingested_records[0]

    def get_status(self) -> Dict[str, Any]:
        """Returns monitor configuration and current statistics."""
        return {
            "imap_host": self.imap_host,
            "imap_port": self.imap_port,
            "imap_user": self.imap_user,
            "sender_rules": self.sender_rules,
            "subject_keywords": self.subject_keywords,
            "check_interval_minutes": settings.inbox_check_interval_minutes,
            "last_check_time": self.last_check_time,
            "total_clippings_ingested": len(self.history),
            "recent_clippings": self.history[:10],
        }

    def get_clippings(self) -> List[Dict[str, Any]]:
        """Returns all ingested clippings."""
        return self.history


# Singleton instance
email_inbox_monitor = EmailInboxMonitor()
