import gzip
import json
import os
import re
from datetime import datetime, timezone, timedelta
import httpx
from bs4 import BeautifulSoup

os.makedirs("data/logos", exist_ok=True)

BKN_HEADERS = {
    "Origin": "https://sscasn.bkn.go.id",
    "Referer": "https://sscasn.bkn.go.id/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
}

PP_BASE = "https://pejuangpns.com"
PP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://pejuangpns.com/",
    "Accept": "text/html,application/json,*/*",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8",
}


def parse_int(val) -> int | None:
    digits = re.sub(r"[^\d]", "", str(val or ""))
    return int(digits) if digits else None


def download_logo(client: httpx.Client, slug: str | None) -> str | None:
    if not slug or not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
        return None
    local_file = f"data/logos/{slug}.webp"
    if not os.path.exists(local_file):
        try:
            lr = client.get(f"{PP_BASE}/public/img/logo-instansi/{slug}.webp", headers=PP_HEADERS)
            if lr.status_code == 200:
                with open(local_file, "wb") as lf:
                    lf.write(lr.content)
        except Exception:
            pass
    return f"./data/logos/{slug}.webp" if os.path.exists(local_file) else None


def sync_bkn(client: httpx.Client):
    r = client.get("https://api-rekrutmen.bkn.go.id/portal/api/event", headers=BKN_HEADERS)
    r.raise_for_status()
    ev_json = r.json()
    with open("data/event.json", "w", encoding="utf-8") as f:
        json.dump(ev_json, f, ensure_ascii=False, separators=(",", ":"))

    event_ids = sorted({e["event_id"] for e in ev_json.get("data", []) if e.get("event_id")})
    for eid in event_ids:
        print(f"Sync BKN spf_{eid}.json.gz...")
        sr = client.get(f"https://api-rekrutmen.bkn.go.id/portal/api/spf/{eid}", headers=BKN_HEADERS)
        sr.raise_for_status()
        with gzip.open(f"data/spf_{eid}.json.gz", "wt", encoding="utf-8", compresslevel=9) as f:
            json.dump(sr.json(), f, ensure_ascii=False, separators=(",", ":"))


def sync_pejuangpns(client: httpx.Client):
    # 1. Ambil metadata instansi + link PDF pengumuman + situs resmi dari formasi-cpns-2026/data.json
    meta_by_slug: dict[str, dict] = {}
    try:
        print("Sync PDF pengumuman & logo instansi...")
        rf = client.get(f"{PP_BASE}/p/formasi-cpns-2026/data.json", headers=PP_HEADERS, follow_redirects=True)
        if rf.status_code == 200:
            raw = rf.json()
            sumber_by_slug: dict[str, list] = {}
            for s in raw.get("sumber", []):
                slug = s.get("i")
                if not slug:
                    continue
                if s.get("pdf") or s.get("ur"):
                    sumber_by_slug.setdefault(slug, []).append({
                        "judul": s.get("j") or "Pengumuman Resmi",
                        "no": s.get("no") or "",
                        "pdf": s.get("pdf") or "",
                        "url": s.get("ur") or "",
                    })
            for ins in raw.get("instansi", []):
                slug = ins.get("s")
                if not slug:
                    continue
                meta_by_slug[slug] = {
                    "slug": slug,
                    "instansi": ins.get("n") or "",
                    "singkatan": ins.get("a") or "",
                    "portal": ins.get("u") or "",
                    "logo": download_logo(client, slug),
                    "dokumen": sumber_by_slug.get(slug, []),
                }
    except Exception as e:
        print(f"Skip metadata PDF: {e}")

    # 2. Ambil data pendaftar & submit terbaru
    print("Sync pejuangpns.com/p/pendaftar-cpns-2026...")
    r = client.get(f"{PP_BASE}/p/pendaftar-cpns-2026", headers=PP_HEADERS, follow_redirects=True)
    r.raise_for_status()

    soup = BeautifulSoup(r.text, "html.parser")
    panels = soup.select("section.pd-panel")
    panel = next((p for p in panels if "hidden" not in (p.get("class") or [])), panels[0] if panels else None)
    if not panel:
        print("Panel pendaftar tidak ditemukan.")
        return

    rilis_label = None
    m_date = re.search(r"Data BKN per ([^.]+)", panel.get_text(" ", strip=True))
    if m_date:
        rilis_label = m_date.group(1).strip()

    results = []
    seen_slugs = set()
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

        logo_path = download_logo(client, slug)
        pelamar = parse_int(row.get("data-pelamar"))
        submit, formasi = 0, None
        for box in row.select("dl > div"):
            dt, dd = box.find("dt"), box.find("dd")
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

        extra = meta_by_slug.get(slug, {}) if slug else {}
        if slug:
            seen_slugs.add(slug)

        if pelamar is not None:
            results.append({
                "slug": slug,
                "instansi": nama,
                "singkatan": singkatan or extra.get("singkatan", ""),
                "pelamar": pelamar,
                "submit": submit,
                "formasi_pp": formasi,
                "baru_dibuka": "baru dibuka" in row.get_text(" ", strip=True).lower(),
                "logo": logo_path or extra.get("logo"),
                "portal": extra.get("portal", ""),
                "dokumen": extra.get("dokumen", []),
            })

    # Tambahkan instansi lain yang punya logo/PDF meski belum masuk tabel pendaftar
    for slug, extra in meta_by_slug.items():
        if slug not in seen_slugs:
            results.append({
                "slug": slug,
                "instansi": extra["instansi"],
                "singkatan": extra["singkatan"],
                "pelamar": None,
                "submit": None,
                "formasi_pp": None,
                "baru_dibuka": False,
                "logo": extra["logo"],
                "portal": extra["portal"],
                "dokumen": extra["dokumen"],
            })

    wib = timezone(timedelta(hours=7))
    payload = {
        "source": "pejuangpns.com",
        "updated_at": rilis_label or datetime.now(wib).strftime("%d %b %Y %H:%M WIB"),
        "data": results,
    }
    with open("data/pendaftar.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"Tersimpan {len(results)} instansi (pendaftar + logo + PDF).")


if __name__ == "__main__":
    with httpx.Client(timeout=30.0) as client:
        sync_bkn(client)
        sync_pejuangpns(client)