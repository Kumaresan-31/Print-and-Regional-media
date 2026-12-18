import json
import logging
from pathlib import Path
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from harvester.config import settings
from harvester.models import SessionInfo

logger = logging.getLogger(__name__)


class SessionManager:
    """
    Manages session persistence and cookies for authenticated sources (e.g. TOI+, The Hindu, etc.)
    """
    def __init__(self, sessions_dir: Optional[Path] = None):
        self.sessions_dir = sessions_dir or settings.sessions_dir
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._sync_root_cookies()

    @staticmethod
    def normalize_source_id(source_id: str) -> str:
        if not source_id:
            return ""
        clean = source_id.strip().lower().replace("-", "_")
        aliases = {
            "dtnext": "dt_next",
            "the_hindu": "the_hindu",
            "hindu": "the_hindu",
            "financialexpress": "financial_express",
            "the_financial_express": "financial_express",
            "lokmat_samachar": "lokmat_samachar",
            "lokmat": "lokmat",
            "loksatta": "loksatta",
            "times_of_india": "toi",
            "toi": "toi",
        }
        return aliases.get(clean, clean)

    def _sync_root_cookies(self):
        """
        Auto-discovers any *_cookies.json in the repository root and imports them
        into data/sessions/ if newer or missing.
        """
        try:
            root_dir = settings.base_dir
            for cookie_file in root_dir.glob("*_cookies.json"):
                base_name = cookie_file.name.replace("_cookies.json", "")
                norm_id = self.normalize_source_id(base_name)
                session_file = self._get_session_path(norm_id)
                # If session file doesn't exist or root cookie file was modified more recently
                if not session_file.exists() or cookie_file.stat().st_mtime > session_file.stat().st_mtime:
                    try:
                        with open(cookie_file, "r", encoding="utf-8-sig") as f:
                            raw = f.read()
                        self.import_cookies_raw(norm_id, raw)
                        logger.info(f"Auto-synced cookies from {cookie_file.name} to session '{norm_id}'")
                    except Exception as ce:
                        logger.warning(f"Could not auto-sync {cookie_file.name}: {ce}")
        except Exception as e:
            logger.debug(f"Root cookie sync skipped: {e}")

    def _get_session_path(self, source_id: str) -> Path:
        norm = self.normalize_source_id(source_id)
        return self.sessions_dir / f"{norm}.json"

    def load_cookies(self, source_id: str) -> List[Dict[str, Any]]:
        """
        Loads cookies list from disk if available, with edition and root fallback.
        """
        norm_id = self.normalize_source_id(source_id)
        file_path = self._get_session_path(norm_id)
        
        # 1. Direct session file
        if file_path.exists():
            try:
                with open(file_path, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                    cookies = data.get("cookies", [])
                    if cookies:
                        return cookies
            except Exception as e:
                logger.error(f"Failed to load cookies for {source_id}: {e}")

        # 2. Check base source if edition specified (e.g. loksatta_mumbai -> loksatta)
        if "_" in norm_id:
            parts = norm_id.split("_")
            for i in range(len(parts) - 1, 0, -1):
                base_cand = "_".join(parts[:i])
                cand_path = self.sessions_dir / f"{base_cand}.json"
                if cand_path.exists():
                    try:
                        with open(cand_path, "r", encoding="utf-8-sig") as f:
                            data = json.load(f)
                            cookies = data.get("cookies", [])
                            if cookies:
                                return cookies
                    except Exception:
                        pass

        # 3. Check root fallback *_cookies.json
        root_cand = settings.base_dir / f"{norm_id}_cookies.json"
        if root_cand.exists():
            try:
                with open(root_cand, "r", encoding="utf-8-sig") as f:
                    raw_data = json.load(f)
                    cookies = raw_data if isinstance(raw_data, list) else raw_data.get("cookies", [])
                    if cookies:
                        self.save_cookies(norm_id, cookies)
                        return cookies
            except Exception:
                pass

        return []

    def get_cookie_dict(self, source_id: str) -> Dict[str, str]:
        """
        Returns cookies in a simple name-value dictionary suitable for requests/aiohttp.
        """
        cookies = self.load_cookies(source_id)
        return {c.get("name"): c.get("value") for c in cookies if c.get("name") and c.get("value")}

    def sanitize_playwright_cookies(self, cookies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Sanitizes raw cookie dictionaries into strict Playwright-compatible format.
        Prevents Playwright crashes on invalid sameSite, domain, or missing fields.
        """
        valid_samesite = {"Strict": "Strict", "Lax": "Lax", "None": "None"}
        pw_cookies = []
        for c in cookies:
            name = c.get("name")
            value = c.get("value")
            if not name or value is None:
                continue
            domain = c.get("domain", "")
            if not domain:
                continue

            cookie_entry: Dict[str, Any] = {
                "name": str(name),
                "value": str(value),
                "domain": str(domain),
                "path": str(c.get("path", "/")),
            }
            if "secure" in c and isinstance(c["secure"], bool):
                cookie_entry["secure"] = c["secure"]
            if "httpOnly" in c and isinstance(c["httpOnly"], bool):
                cookie_entry["httpOnly"] = c["httpOnly"]

            # Validate sameSite strictly
            ss = c.get("sameSite")
            if ss and isinstance(ss, str):
                ss_title = ss.capitalize()
                if ss_title in valid_samesite:
                    cookie_entry["sameSite"] = valid_samesite[ss_title]

            # Expiration
            exp = c.get("expirationDate") or c.get("expires") or c.get("expiry")
            if exp and isinstance(exp, (int, float)) and exp > 0:
                cookie_entry["expires"] = float(exp)

            pw_cookies.append(cookie_entry)
        return pw_cookies

    def save_cookies(self, source_id: str, cookies: List[Dict[str, Any]]) -> Path:
        """
        Saves normalized cookie dicts into a persistent JSON session file.
        """
        norm_id = self.normalize_source_id(source_id)
        file_path = self._get_session_path(norm_id)
        # Deduplicate and normalize cookies
        normalized_map = {}
        for c in cookies:
            name = c.get("name")
            if not name:
                continue
            key = (c.get("domain"), name, c.get("path", "/"))
            exp = c.get("expirationDate") or c.get("expires") or c.get("expiry")
            if exp and isinstance(exp, (int, float)) and exp > 0:
                c["expirationDate"] = exp
                c["expires"] = exp
                c["expiry"] = exp
            if key in normalized_map:
                existing_exp = normalized_map[key].get("expirationDate") or 0
                new_exp = exp or 0
                if new_exp >= existing_exp:
                    normalized_map[key] = c
            else:
                normalized_map[key] = c

        cleaned_cookies = list(normalized_map.values())
        data = {
            "source_id": norm_id,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "cookies": cleaned_cookies
        }
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        logger.info(f"Saved {len(cleaned_cookies)} cookies for source '{norm_id}' to {file_path}")
        return file_path

    def import_cookies_raw(self, source_id: str, raw_text: str) -> int:
        """
        Imports cookies from either JSON string (including concatenated arrays) or Netscape cookie format.
        """
        norm_id = self.normalize_source_id(source_id)
        cookies = []
        raw_text = raw_text.strip()
        
        # Try JSON parsing (handles single or multiple concatenated JSON arrays/objects)
        if raw_text.startswith("[") or raw_text.startswith("{"):
            decoder = json.JSONDecoder()
            idx = 0
            while idx < len(raw_text):
                while idx < len(raw_text) and raw_text[idx].isspace():
                    idx += 1
                if idx >= len(raw_text):
                    break
                try:
                    obj, end_idx = decoder.raw_decode(raw_text, idx)
                    if isinstance(obj, list):
                        cookies.extend(obj)
                    elif isinstance(obj, dict):
                        if "cookies" in obj and isinstance(obj["cookies"], list):
                            cookies.extend(obj["cookies"])
                        else:
                            cookies.append(obj)
                    idx = end_idx
                except json.JSONDecodeError:
                    break
        
        # Try Netscape format
        if not cookies:
            lines = raw_text.splitlines()
            for line in lines:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 7:
                    exp_val = int(parts[4]) if parts[4].isdigit() else -1
                    cookies.append({
                        "domain": parts[0],
                        "httpOnly": parts[1].upper() == "TRUE",
                        "path": parts[2],
                        "secure": parts[3].upper() == "TRUE",
                        "expires": exp_val,
                        "expirationDate": exp_val,
                        "expiry": exp_val,
                        "name": parts[5],
                        "value": parts[6],
                    })

        if cookies:
            self.save_cookies(norm_id, cookies)
            # Synchronize multi-edition sessions
            if norm_id == "loksatta":
                for ed in ["mumbai", "pune", "nagpur", "nashik", "nasik", "ahilyanagar", "sambhajinagar"]:
                    self.save_cookies(f"loksatta_{ed}", cookies)
            elif norm_id == "financial_express":
                self.save_cookies("financialexpress", cookies)
                for ed in ["delhi", "mumbai", "bengaluru", "chennai", "kolkata", "lucknow", "hyderabad", "ahmedabad", "pune", "chandigarh", "kochi"]:
                    self.save_cookies(f"financial_express_{ed}", cookies)
            elif norm_id == "lokmat":
                self.save_cookies("lokmat_samachar", cookies)
                for ed in ["pune", "mumbai", "nagpur", "nashik", "aurangabad"]:
                    self.save_cookies(f"lokmat_{ed}", cookies)
                for ed in ["nagpur", "aurangabad"]:
                    self.save_cookies(f"lokmat_samachar_{ed}", cookies)
            elif norm_id == "dt_next":
                self.save_cookies("dtnext", cookies)
            elif norm_id == "the_hindu":
                for ed in ["chennai", "delhi", "bengaluru", "hyderabad", "mumbai", "national"]:
                    self.save_cookies(f"the_hindu_{ed}", cookies)
            return len(cookies)
        return 0

    def get_session_info(self, source_id: str, source_name: str) -> SessionInfo:
        """
        Retrieves status of session file and validity for dashboard UI.
        """
        norm_id = self.normalize_source_id(source_id)
        cookies = self.load_cookies(norm_id)
        file_path = self._get_session_path(norm_id)
        
        if not file_path.exists() or not cookies:
            return SessionInfo(
                source_id=norm_id,
                source_name=source_name,
                has_session=False,
                cookie_count=0,
                is_valid=False
            )
            
        now_ts = datetime.now().timestamp()
        
        # Transient analytics / tracking cookies that shouldn't invalidate user auth sessions
        ephemeral_prefixes = ("_gat", "_dc_gtm", "_chartbeat", "sessiontraffic", "_cb", "_gid")
        
        future_expiries: List[datetime] = []
        all_expiries: List[float] = []
        has_future_auth = False
        
        auth_keywords = ("token", "jwt", "auth", "sso", "user", "session", "rwmy", "upssid", "fpid", "fpuuid")

        for c in cookies:
            name = (c.get("name") or "").lower()
            exp = c.get("expires") or c.get("expiry") or c.get("expirationDate")
            
            # Skip ephemeral tracking pixels from expiry decision
            if any(name.startswith(p) for p in ephemeral_prefixes):
                continue
                
            if exp and isinstance(exp, (int, float)) and exp > 0:
                all_expiries.append(exp)
                dt = datetime.fromtimestamp(exp)
                if exp > now_ts:
                    future_expiries.append(dt)
                    if any(k in name for k in auth_keywords):
                        has_future_auth = True

        # Valid if has future-expiring cookies or if session-only cookies (no explicit exp)
        if future_expiries:
            valid = True
            min_expiry = min(future_expiries)
        elif not all_expiries:
            # Session-based cookies without absolute timestamps
            valid = True
            min_expiry = None
        else:
            # All non-ephemeral timestamped cookies are in the past
            valid = False
            min_expiry = datetime.fromtimestamp(max(all_expiries))
                    
        return SessionInfo(
            source_id=norm_id,
            source_name=source_name,
            has_session=True,
            cookie_count=len(cookies),
            expires_at=min_expiry,
            is_valid=valid,
            last_updated=datetime.fromtimestamp(file_path.stat().st_mtime)
        )

    def get_active_session_sources(self) -> List[str]:
        """
        Returns a sorted list of unique normalized source IDs that currently have valid active sessions.
        """
        active = set()
        for f in self.sessions_dir.glob("*.json"):
            sid = f.stem
            info = self.get_session_info(sid, sid)
            if info.has_session and info.is_valid:
                active.add(self.normalize_source_id(sid))
        return sorted(active)

    def list_all_sessions(self) -> List[SessionInfo]:
        """
        Returns session info for all session files in data/sessions.
        """
        sessions = []
        for f in self.sessions_dir.glob("*.json"):
            sid = f.stem
            sessions.append(self.get_session_info(sid, sid))
        return sessions


session_manager = SessionManager()

