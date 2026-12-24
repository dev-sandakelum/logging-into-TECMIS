#!/usr/bin/env python3
"""
TECMIS Notices scraper
======================

Logs into TECMIS (Faculty of Technology, University of Ruhuna), opens the
NOTICE page (forms/form_53_a.php), extracts every notice from the
"Most Recent Notices" and "Previous Notices" tables, and writes:

  * data/notices.json  - canonical machine-readable data (deterministic:
                         byte-identical when the notices did not change, so
                         the GitHub Action only commits real updates)
  * NOTICES.md         - human-readable rendering for browsing on GitHub

Optionally (DOWNLOAD_PDFS=1) it also downloads every attachment into
data/attachments/.

Environment variables / .env file:
  TECMIS_USER         student/staff index number  (required for live mode)
  TECMIS_PASS         TECMIS password            (required for live mode)
  IGNORE_SSL_ERRORS   1 = skip TLS verification (fallback only; the current
                      certificate is valid)
  DOWNLOAD_PDFS       1 = download attachments to data/attachments/

Testing without credentials:
  python scrape.py --parse-file "notices.html"
  (parses a previously saved NOTICE page and writes the same outputs)
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://paravi.ruh.ac.lk/tecmis/"
LOGIN_URL = BASE_URL + "login.php"
NOTICES_URL = BASE_URL + "forms/form_53_a.php"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# The two section headings on the NOTICE page, mapped to stable keys.
SECTION_MAP = {
    "most recent notices": "recent",
    "previous notices": "previous",
}
SECTION_TITLES = {"recent": "Most Recent Notices", "previous": "Previous Notices"}

DATE_TIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})/(\d{2}:\d{2})$")

# Content types that mean "this is a document, not an HTML page".
DOC_CONTENT_TYPES = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/octet-stream": ".bin",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def load_dotenv(path: Path = Path(__file__).with_name(".env")) -> None:
    """Tiny .env loader (KEY=VALUE lines) - environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        if key and key not in __import__("os").environ:
            __import__("os").environ[key] = value


def retry(fn, tries: int = 3, backoff: float = 5.0):
    """Run a request callable with retries on transient network errors."""
    last_exc = None
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except requests.RequestException as exc:
            last_exc = exc
            if attempt == tries:
                raise
            print(f"[warn] network error ({exc}); retry {attempt}/{tries - 1} "
                  f"in {backoff * attempt:.0f}s", file=sys.stderr)
            time.sleep(backoff * attempt)
    raise last_exc  # unreachable, keeps type-checkers happy


# --------------------------------------------------------------------------- #
# Live mode: login + fetch the NOTICE page
# --------------------------------------------------------------------------- #
def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Referer": BASE_URL + "index.php",
    })
    if __import__("os").environ.get("IGNORE_SSL_ERRORS") == "1":
        session.verify = False
        requests.packages.urllib3.disable_warnings()  # type: ignore[attr-defined]
    return session


def login_and_fetch(user: str, password: str) -> tuple[requests.Session, str]:
    """POST the login form, then fetch the NOTICE page and validate it."""
    session = make_session()

    entry = BASE_URL + "index.php"
    print(f"[1/3] Opening {entry}", flush=True)
    try:
        login_page = retry(lambda: session.get(entry, timeout=(20, 60)))
    except requests.ConnectTimeout:
        raise SystemExit(
            f"Connection to {BASE_URL}index.php timed out before login. "
            "No credentials were sent. Check connectivity from the runner. "
            "If this persists in GitHub Actions, set the TECMIS_RUNNER repository "
            "variable to a trusted Linux runner label with access to TECMIS."
        ) from None
    login_page.raise_for_status()

    page = BeautifulSoup(login_page.content, "html.parser")
    password_field = page.select_one('input[name="upwd"]')
    form = password_field.find_parent("form") if password_field else None
    if (login_page.url != entry or not form or not form.select_one('input[name="uname"]')
            or form.get("method", "").lower() != "post"
            or urljoin(entry, form.get("action", "")) != LOGIN_URL):
        raise SystemExit("Unexpected TECMIS login form. No credentials were sent.")
    fields = {i["name"]: i.get("value", "") for i in form.select('input[type="hidden"][name]')}
    fields.update(uname=user, upwd=password)
    print("[2/3] Submitting the TECMIS login form ...", flush=True)
    response = session.post(
        LOGIN_URL,
        data=fields,
        headers={"Referer": login_page.url},
        timeout=60,
        allow_redirects=False,
    )
    if response.is_redirect:
        destination = urljoin(LOGIN_URL, response.headers["Location"])
        if not destination.startswith(BASE_URL) or response.status_code not in (301, 302, 303):
            raise SystemExit("Unexpected TECMIS login redirect. Stopping.")
        response = retry(lambda: session.get(destination, timeout=60))
    response.raise_for_status()

    if urlparse(response.url).path.lower().endswith("/mpcng.php"):
        raise SystemExit(
            "TECMIS redirected you to the password-change page.\n"
            "Complete the change in your browser, then retry with the new password. "
            "Update TECMIS_PASS for GitHub Actions too."
        )

    if "Welcome!" not in response.text and "Log Out" not in response.text:
        active_html = re.sub(r"<!--.*?-->", "", response.text, flags=re.S)
        if "mpcng.php" in active_html.lower():
            raise SystemExit(
                "The login page references a password change, but no redirect was confirmed.\n"
                "Sign in through your browser to check whether TECMIS requires a change."
            )

    def login_required(html):
        return "You Have Not Permission" in html or BeautifulSoup(
            html, "html.parser"
        ).select_one('form input[name="upwd"]') is not None

    if login_required(response.text):
        raise SystemExit("TECMIS returned the login form or denied access. Check your credentials.")
    print("[3/3] Opening the NOTICE page ...", flush=True)
    notices_page = retry(lambda: session.get(
        NOTICES_URL, headers={"Referer": response.url}, timeout=60
    ))
    notices_page.raise_for_status()
    html = notices_page.text

    if login_required(html):
        raise SystemExit(
            "Login failed: TECMIS did not accept the credentials.\n"
            "Check the TECMIS_USER / TECMIS_PASS secrets "
            "(or your .env file when running locally)."
        )
    return session, html


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def notice_id(url: str) -> str:
    """Stable id: the noticeid query param when present, else the filename."""
    query = parse_qs(urlparse(url).query)
    if "noticeid" in query:
        return f"notice-{query['noticeid'][0]}"
    filename = Path(unquote(urlparse(url).path)).name
    return f"file-{filename}"


def fix_raw_html(html: str) -> str:
    """Repair TECMIS markup quirks before parsing.

    The live page writes links as `?taskf=incl&noticeid=3190` with a bare `&`.
    HTML parsers decode `&not` as the entity "¬", producing `¬iceid=3190` and
    losing the notice id. Escaping the ampersand keeps the URL intact.
    """
    return re.sub(r"&(?=noticeid=)", "&amp;", html)


def cell_text(td) -> str:
    """Text that belongs to this <td> only.

    The live page does not close its <td> tags, so html.parser nests each cell
    inside the previous one and get_text() would return the whole rest of the
    row. Only the cell's direct text (plus inline tags that are not cells) is
    taken here.
    """
    parts = []
    for child in td.children:
        if getattr(child, "name", None) in ("td", "tr"):
            break  # the next (unclosed) cell starts here
        parts.append(child if isinstance(child, str) else child.get_text())
    return " ".join("".join(parts).split())


def parse_notices(html: str, base_url: str = NOTICES_URL) -> list[dict]:
    """Extract every notice row from the NOTICE page.

    Page structure (verified against the live site):
      <h3>Most Recent Notices</h3><table>... <tr class="trbgc"> 4 <td>s
      <h3>Previous Notices</h3><table>... same shape
    Columns: No | Add Date / Time | Title | Download Link
    """
    soup = BeautifulSoup(fix_raw_html(html), "html.parser")
    by_id: dict[str, dict] = {}

    for h3 in soup.find_all("h3"):
        heading = h3.get_text(strip=True).lower()
        section = next(
            (key for text, key in SECTION_MAP.items() if text in heading), None
        )
        if section is None:
            continue
        table = h3.find_next("table")
        if table is None:
            continue

        for tr in table.find_all("tr", class_="trbgc"):
            cells = tr.find_all("td")
            if len(cells) < 4:
                continue

            raw_no = cell_text(cells[0])
            raw_datetime = cell_text(cells[1])
            title = cell_text(cells[2])

            anchor = cells[3].find("a")
            href = anchor.get("href", "").strip() if anchor else ""
            href = href.replace("¬iceid=", "&noticeid=")  # safety net for "&not" decoding
            url = urljoin(base_url, href) if href else ""

            match = DATE_TIME_RE.match(raw_datetime)
            posted_at = f"{match.group(1)} {match.group(2)}" if match else raw_datetime

            path_file = unquote(urlparse(url).path) if url else ""
            entry = {
                "id": notice_id(url) if url else f"row-{raw_no}-{posted_at}",
                "section": section,
                "no": int(raw_no) if raw_no.isdigit() else raw_no,
                "posted_at": posted_at,
                "title": title,
                "url": url,
                "file": Path(path_file).name if path_file and path_file != "/tecmis/forms/form_53_a.php" else None,
            }
            # If the same notice somehow appears in both sections, keep the
            # "recent" occurrence.
            existing = by_id.get(entry["id"])
            if existing is None or (existing["section"] != "recent" and section == "recent"):
                by_id[entry["id"]] = entry

    notices = sorted(
        by_id.values(),
        key=lambda n: (n["posted_at"], str(n["title"])),
        reverse=True,
    )
    return notices


DOC_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                  ".jpg", ".jpeg", ".png")


def parse_notice_content(html: str, base_url: str = NOTICES_URL) -> dict | None:
    """Extract the body of a text notice (form_53_a.php?taskf=incl&noticeid=N).

    Opening such a notice reloads the NOTICE page with the notice shown on top:
      <strong><u><center>TITLE</center></u></strong><br>
      <div id="m"> ...notice HTML... </div>
      <div align="center"><h3>Most Recent Notices</h3> ...tables...
    Returns {"content": text, "links": [urls]} or None if not found.
    """
    soup = BeautifulSoup(fix_raw_html(html), "html.parser")
    body = soup.find("div", id="m")
    if body is None:
        return None
    # If the div is not closed properly the notice tables end up inside it.
    for el in body.find_all(["h3", "table"]):
        el.decompose()

    links: list[str] = []
    for tag, attr in (("a", "href"), ("img", "src")):
        for el in body.find_all(tag):
            ref = (el.get(attr) or "").strip()
            if not ref or ref.startswith(("#", "javascript:", "mailto:", "data:")):
                continue
            full = urljoin(base_url, ref).replace(" ", "%20")
            if full not in links:
                links.append(full)

    # Line breaks only at block-level tags; inline tags (<strong>, <a>, <span>)
    # stay inside their sentence.
    for br in body.find_all("br"):
        br.replace_with("\n")
    for block in body.find_all(["p", "div", "li", "tr", "h1", "h2", "h4", "h5", "h6"]):
        block.insert_before("\n")
        block.insert_after("\n")
    for li in body.find_all("li"):
        li.insert(0, "- ")
    text = body.get_text().replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    content = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    if not content and not links:
        return None
    return {"content": content, "links": links}


def attach_notice_contents(session: requests.Session, notices: list[dict],
                           previous: dict[str, dict]) -> None:
    """Fetch the body of every text notice (those without a direct file).

    Content already saved in a previous run is reused, so each notice page is
    only fetched once.
    """
    fetched = reused = failed = 0
    for notice in notices:
        if "noticeid=" not in (notice.get("url") or ""):
            continue
        old = previous.get(notice["id"])
        if old and old.get("content"):
            notice["content"] = old["content"]
            notice["links"] = old.get("links", [])
            reused += 1
            continue
        try:
            resp = retry(lambda u=notice["url"]: session.get(u, timeout=60))
            resp.raise_for_status()
            if "name='uname'" in resp.text:
                raise RuntimeError("session expired (login form returned)")
            parsed = parse_notice_content(resp.text)
            if parsed is None:
                raise RuntimeError("notice body (<div id='m'>) not found")
            notice["content"] = parsed["content"]
            notice["links"] = parsed["links"]
            fetched += 1
            time.sleep(0.5)  # be gentle with the university server
        except Exception as exc:  # noqa: BLE001 - keep going notice by notice
            failed += 1
            print(f"[warn] could not fetch notice {notice['id']}: {exc}", file=sys.stderr)
    print(f"Text notices: {fetched} fetched, {reused} reused, {failed} failed.")


def load_previous(out_dir: Path) -> dict[str, dict]:
    path = out_dir / "data" / "notices.json"
    try:
        return {n["id"]: n for n in json.loads(path.read_text(encoding="utf-8"))}
    except Exception:  # noqa: BLE001 - missing/corrupt file just means no cache
        return {}


# --------------------------------------------------------------------------- #
# Output writing
# --------------------------------------------------------------------------- #
def md_escape(text: str) -> str:
    return text.replace("|", "\\|").replace("[", "\\[").replace("]", "\\]")


def render_markdown(notices: list[dict]) -> str:
    counts = {key: sum(1 for n in notices if n["section"] == key)
              for key in ("recent", "previous")}
    newest = notices[0]["posted_at"] if notices else "n/a"
    # NOTE: "latest notice" time is derived from the data (not the run time),
    # so an unchanged scrape produces a byte-identical file.
    lines = [
        "# TECMIS Notices",
        "",
        "Notices scraped from the [TECMIS NOTICE page]"
        f"({NOTICES_URL}) — Faculty of Technology, University of Ruhuna.",
        "",
        f"Latest notice: **{newest}** — {len(notices)} notices total "
        f"({counts['recent']} recent · {counts['previous']} previous).",
        "",
    ]
    for key in ("recent", "previous"):
        rows = [n for n in notices if n["section"] == key]
        if not rows:
            continue
        lines += [f"## {SECTION_TITLES[key]}", "",
                  "| # | Posted | Title | Attachment |",
                  "|---|--------|-------|------------|"]
        for n in rows:
            link = f"[Download]({n['url']})" if n["url"] else "—"
            lines.append(
                f"| {n['no']} | {n['posted_at']} | {md_escape(n['title'])} | {link} |"
            )
        lines.append("")
    lines.append("")
    return "\n".join(lines)


def write_outputs(notices: list[dict], out_dir: Path) -> tuple[Path, Path]:
    data_dir = out_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    json_path = data_dir / "notices.json"
    json_path.write_text(
        json.dumps(notices, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    md_path = out_dir / "NOTICES.md"
    md_path.write_text(render_markdown(notices), encoding="utf-8")
    return json_path, md_path


# --------------------------------------------------------------------------- #
# Optional attachment download
# --------------------------------------------------------------------------- #
def download_attachments(session: requests.Session, notices: list[dict],
                          out_dir: Path) -> None:
    att_dir = out_dir / "data" / "attachments"
    att_dir.mkdir(parents=True, exist_ok=True)
    downloaded = skipped = failed = 0

    for notice in notices:
        url = notice["url"]
        if not url:
            continue
        try:
            response = retry(lambda u=url: session.get(u, timeout=120))
            response.raise_for_status()

            if notice["file"]:
                filename = notice["file"]
            else:
                content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                if content_type == "text/html" or "text/html" in content_type:
                    filename = f"{notice['id']}.html"
                else:
                    suffix = DOC_CONTENT_TYPES.get(content_type)
                    if suffix is None:
                        suffix = Path(urlparse(response.url).path).suffix or ".bin"
                    filename = f"{notice['id']}{suffix}"

            target = att_dir / re.sub(r"[<>:\"/\\|?*]", "_", filename)
            if target.exists() and target.stat().st_size > 0:
                skipped += 1
                continue
            target.write_bytes(response.content)
            downloaded += 1
            print(f"  saved {target.name}")
        except Exception as exc:  # noqa: BLE001 - keep going notice by notice
            failed += 1
            print(f"[warn] could not download {notice['id']}: {exc}", file=sys.stderr)

    print(f"Attachments: {downloaded} downloaded, {skipped} already present, {failed} failed.")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape TECMIS notices.")
    parser.add_argument(
        "--parse-file",
        help="Parse a saved NOTICE-page HTML file instead of logging in (testing).",
    )
    parser.add_argument(
        "--out-dir",
        default=".",
        help="Directory in which data/ and NOTICES.md are written (default: cwd).",
    )
    parser.add_argument(
        "--prompt-login", action="store_true",
        help="Enter TECMIS credentials interactively without saving them.",
    )
    args = parser.parse_args()
    if args.prompt_login and args.parse_file:
        parser.error("--prompt-login requires live mode")

    load_dotenv()
    out_dir = Path(args.out_dir).resolve()

    session = None
    if args.parse_file:
        html = Path(args.parse_file).read_text(encoding="utf-8", errors="replace")
        print(f"Parsing saved page: {args.parse_file}")
    else:
        user = __import__("os").environ.get("TECMIS_USER", "")
        password = __import__("os").environ.get("TECMIS_PASS", "")
        if args.prompt_login:
            from getpass import getpass

            if not sys.stdin.isatty():
                parser.error("--prompt-login requires an interactive terminal")
            user = input("TECMIS username: ").strip()
            password = getpass("TECMIS password: ")
        if not user or not password:
            raise SystemExit(
                "TECMIS_USER / TECMIS_PASS are not set.\n"
                "Add them as repository secrets (GitHub Actions) or to a local "
                ".env file, use --prompt-login locally, or use --parse-file for offline testing."
            )
        session, html = login_and_fetch(user, password)

    notices = parse_notices(html)
    if not notices:
        raise SystemExit(
            "No notices were parsed - the NOTICE page layout may have changed."
        )

    # Text-only notices: open each one (logged-in session) and save its body.
    if session is not None:
        print("Fetching text notice contents ...")
        attach_notice_contents(session, notices, load_previous(out_dir))

    json_path, md_path = write_outputs(notices, out_dir)
    recent = sum(1 for n in notices if n["section"] == "recent")
    previous = len(notices) - recent
    print(f"Parsed {len(notices)} notices ({recent} recent, {previous} previous).")
    print(f"Newest: {notices[0]['posted_at']} - {notices[0]['title']}")
    print(f"Wrote {json_path}")
    print(f"Wrote {md_path}")

    if __import__("os").environ.get("DOWNLOAD_PDFS") == "1" and session is not None:
        # reuse the logged-in session (a fresh one would get the login page)
        print("DOWNLOAD_PDFS=1 - downloading attachments ...")
        download_attachments(session, notices, out_dir)


if __name__ == "__main__":
    main()
