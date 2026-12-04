import re
import time
from datetime import datetime, timezone, timedelta
import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="Cek Formasi CPNS")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BKN_BASE = "https://api-rekrutmen.bkn.go.id"
BKN_HEADERS = {
    "Origin": "https://sscasn.bkn.go.id",
    "Referer": "https://sscasn.bkn.go.id/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Accept": "*/*",
}

PP_BASE = "https://pejuangpns.com"
PP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://pejuangpns.com/",
    "Accept": "text/html,application/json,*/*",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8",
}

_cache: dict[str, tuple[float, object]] = {}
_logo_cache: dict[str, bytes] = {}
BKN_TTL = 300
PP_TTL = 900


def parse_int(val) -> int | None:
    if isinstance(val, (int, float)):
        return int(val)
    digits = re.sub(r"[^\d]", "", str(val or ""))
    return int(digits) if digits else None


async def fetch_bkn(path: str, force: bool = False):
    now = time.time()
    if not force and path in _cache and now - _cache[path][0] < BKN_TTL:
        return _cache[path][1]

    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.get(f"{BKN_BASE}{path}", headers=BKN_HEADERS)
            resp.raise_for_status()
            data = resp.json()
            _cache[path] = (now, data)
            return data
        except httpx.HTTPStatusError as e:
            raise HTTPException(status_code=e.response.status_code, detail=f"BKN Error: {e.response.text[:200]}")
        except httpx.RequestError as e:
            raise HTTPException(status_code=502, detail=f"Gagal terhubung ke server BKN: {e}")


def parse_pejuangpns_pendaftar(html: str) -> tuple[list[dict], str | None]:
    soup = BeautifulSoup(html, "html.parser")

    # Ambil panel rilis terbaru (yang aktif / tidak hidden)
    panels = soup.select("section.pd-panel")
    panel = next((p for p in panels if "hidden" not in (p.get("class") or [])), panels[0] if panels else None)
    if not panel:
        return [], None

    # Ambil keterangan tanggal rilis BKN
    rilis_label = None
    m_date = re.search(r"Data BKN per ([^.]+)", panel.get_text(" ", strip=True))
    if m_date:
        rilis_label = m_date.group(1).strip()

    results = []
    for row in panel.select("li.pd-row"):
        link = row.select_one("a[href*='instansi=']")
        img = row.select_one("img[src*='logo-instansi']")

        nama = (link.get("title") or link.get_text(strip=True)).strip() if link else ""
        singkatan = link.get_text(strip=True) if link else ""
        if not nama:
            continue

        slug = None
        if img:
            m = re.search(r"logo-instansi/([^/?#]+)\.webp", img.get("src", ""))
            if m:
                slug = m.group(1)
        if not slug and link:
            m = re.search(r"instansi=([^&#]+)", link.get("href", ""))
            if m:
                slug = m.group(1)

        pelamar = parse_int(row.get("data-pelamar"))
        submit = 0
        formasi = None

        for box in row.select("dl > div"):
            dt = box.find("dt")
            dd = box.find("dd")
            if not dt or not dd:
                continue
            label = dt.get_text(strip=True).lower()
            val = parse_int(dd.get_text(strip=True))
            if "pelamar" in label and pelamar is None:
                pelamar = val
            elif "submit" in label and val is not None:
                submit = val
            elif "formasi" in label and val is not None:
                formasi = val

        if pelamar is not None:
            results.append({
                "instansi": nama,
                "singkatan": singkatan,
                "pelamar": pelamar,
                "submit": submit,
                "formasi_pp": formasi,
                "baru_dibuka": "baru dibuka" in row.get_text(" ", strip=True).lower(),
                "logo": f"/api/logo/{slug}.webp" if slug else None,
            })

    return results, rilis_label


@app.get("/")
async def index():
    return FileResponse("index.html")


@app.get("/api/event")
async def get_events(refresh: bool = False):
    return await fetch_bkn("/portal/api/event", force=refresh)


@app.get("/api/spf/{event_id}")
async def get_spf(event_id: str, refresh: bool = False):
    return await fetch_bkn(f"/portal/api/spf/{event_id}", force=refresh)


@app.get("/api/logo/{slug}.webp")
async def get_logo(slug: str):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
        raise HTTPException(status_code=400, detail="Invalid slug")
    if slug in _logo_cache:
        return Response(content=_logo_cache[slug], media_type="image/webp")

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        r = await client.get(f"{PP_BASE}/public/img/logo-instansi/{slug}.webp", headers=PP_HEADERS)
        if r.status_code != 200:
            raise HTTPException(status_code=404, detail="Logo not found")
        _logo_cache[slug] = r.content
        return Response(content=r.content, media_type="image/webp")


@app.get("/api/pendaftar")
async def get_pendaftar(refresh: bool = False):
    key = "pejuangpns_pendaftar"
    now = time.time()
    if not refresh and key in _cache and now - _cache[key][0] < PP_TTL:
        return _cache[key][1]

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        try:
            r = await client.get(f"{PP_BASE}/p/pendaftar-cpns-2026", headers=PP_HEADERS)
            r.raise_for_status()
            results, rilis_label = parse_pejuangpns_pendaftar(r.text)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Gagal ambil data pejuangpns.com: {e}")

    wib = timezone(timedelta(hours=7))
    payload = {
        "source": "pejuangpns.com",
        "updated_at": rilis_label or datetime.now(wib).strftime("%d %b %Y %H:%M WIB"),
        "data": results,
    }
    if results:
        _cache[key] = (now, payload)
    return payload