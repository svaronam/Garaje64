"""Diagnóstico de las fuentes de precio. Uso:  cd ~/Garaje64/servidor && python3 diagnostico.py"""
import http.cookiejar
import urllib.error
import urllib.request

import garaje64 as g

cfg = g.load_config()


def probar(nombre, fn):
    try:
        print(f"[OK]    {nombre}: {fn()}")
    except urllib.error.HTTPError as e:
        cuerpo = e.read().decode(errors="replace").replace("\n", " ")
        print(f"[{e.code}]   {nombre}: {cuerpo[:300]}")
    except Exception as e:
        print(f"[ERROR] {nombre}: {e!r}")


def vinted_portada():
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", g.UA_WEB), ("Accept-Language", "es-ES,es;q=0.9")]
    r = op.open("https://www.vinted.es/", timeout=30)
    r.read()
    return f"HTTP {r.status}, url final {r.geturl()}, cookies {sorted(c.name for c in cj)}"


def ebay_token():
    g._ebay_tok.update(t=None, exp=0)
    return "token conseguido (" + g.ebay_token(cfg)[:10] + "…)"


def ebay_vendidos_web():
    req = urllib.request.Request(
        "https://www.ebay.es/sch/i.html?_nkw=hot+wheels+porsche&LH_Sold=1&LH_Complete=1",
        headers={"User-Agent": g.UA_WEB, "Accept-Language": "es-ES,es;q=0.9", "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=30) as r:
        h = r.read().decode(errors="replace")
    return f"HTTP {r.status}, {len(h)} bytes, s-item={h.count('s-item')}, s-card={h.count('s-card')}"


cert = cfg.get("ebay_cert_id", "")
tipo = "PRODUCCIÓN" if cert.startswith("PRD-") else "SANDBOX" if cert.startswith("SBX-") else "desconocido"
print(f"eBay App ID: {cfg.get('ebay_app_id') or '(vacío)'}")
print(f"eBay Cert ID: {len(cert)} caracteres, tipo {tipo}")
if cert and tipo != "PRODUCCIÓN":
    print("  ¡Ojo! El Cert ID de producción empieza por PRD-. Si tiene forma de UUID (8-4-4-4-12), es el Dev ID.")
print()
probar("Wallapop", lambda: f"{len(g.precios_wallapop('hot wheels porsche', cfg))} anuncios")
probar("Vinted portada", vinted_portada)
probar("Vinted búsqueda", lambda: f"{len(g.precios_vinted('hot wheels porsche', cfg))} anuncios")
probar("eBay token", ebay_token)
probar("eBay en venta", lambda: f"{len(g.precios_ebay('hot wheels porsche', cfg))} anuncios UE")
probar("eBay vendidos (web)", ebay_vendidos_web)
probar("eBay vendidos (con sesión)", lambda: f"{len(g.precios_ebay_vendidos('hot wheels porsche', cfg))} ventas UE")
