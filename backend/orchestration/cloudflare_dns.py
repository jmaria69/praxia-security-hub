"""Registro DNS en Cloudflare para los proyectos que se dan de alta en praxialabs.com.

Los DNS de praxialabs.com están en Cloudflare, pero Vercel solo da de alta el dominio
en su lado (`vercel domains add`). Este módulo crea o actualiza el CNAME hacia Vercel
y decide si pasa por el proxy de Cloudflare (nube naranja):

* Un nivel bajo praxialabs.com (``marketingia.praxialabs.com``): con proxy. Así tiene
  el WAF y los registros que lee SIAM, igual que la web principal.
* Dos o más niveles (``www.marketingia.praxialabs.com``): sin proxy. El certificado
  universal de Cloudflare solo cubre ``*.praxialabs.com``; con proxy daría error de HTTPS.

Visibilidad:

* ``publica`` (landings, webs de producto): indexable.
* ``app`` (paneles, demos, logins): además se añade el host a la regla de Cloudflare
  «noindex subdominios apps» (cabecera ``X-Robots-Tag: noindex, nofollow``). Si el
  token no tiene permiso sobre las reglas, se devuelve el aviso para hacerlo a mano.

Claves: ``CLOUDFLARE_DNS_API_TOKEN`` (token propio con permisos Zona → DNS: Editar y
Zona → Reglas de transformación: Editar en praxialabs.com; si no existe se usa
``CLOUDFLARE_API_TOKEN``) y ``CLOUDFLARE_ZONE_ID``, del entorno o, si no están, de la
fuente única ``web/.env.local`` del monorepo.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

ZONA = "praxialabs.com"
API = "https://api.cloudflare.com/client/v4"
DESTINO_VERCEL = "cname.vercel-dns.com"
REGLA_NOINDEX = "noindex subdominios apps"
VISIBILIDADES = ("publica", "app")


def niveles_bajo_zona(host: str, zona: str = ZONA) -> int:
    """Cuántas etiquetas hay delante de la zona: marketingia.praxialabs.com → 1."""
    host = host.lower().rstrip(".")
    if host == zona:
        return 0
    if not host.endswith("." + zona):
        raise ValueError(f"{host} no está bajo {zona}")
    return host[: -len(zona) - 1].count(".") + 1


def usar_proxy(host: str) -> bool:
    """Con proxy solo si el certificado universal (*.praxialabs.com) lo cubre."""
    return niveles_bajo_zona(host) == 1


def leer_claves(env: Dict[str, str], env_local: Optional[Path]) -> Dict[str, str]:
    """Token de DNS (o el genérico) y zona; el entorno manda sobre web/.env.local."""
    nombres = ("CLOUDFLARE_DNS_API_TOKEN", "CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ZONE_ID")
    vals = {k: env.get(k, "") for k in nombres}
    if env_local and env_local.exists():
        for linea in env_local.read_text(encoding="utf-8").splitlines():
            if "=" not in linea or linea.lstrip().startswith("#"):
                continue
            k, v = linea.split("=", 1)
            k = k.strip().removeprefix("export ").strip()
            if k in vals and not vals[k]:
                vals[k] = v.strip().strip('"').strip("'")
    return {"CLOUDFLARE_API_TOKEN": vals["CLOUDFLARE_DNS_API_TOKEN"] or vals["CLOUDFLARE_API_TOKEN"],
            "CLOUDFLARE_ZONE_ID": vals["CLOUDFLARE_ZONE_ID"]}


def _hosts_de_expresion(expr: str) -> list[str]:
    return re.findall(r'"([^"]+)"', expr)


def _expresion_con_hosts(hosts: list[str]) -> str:
    return "(http.host in {" + " ".join(f'"{h}"' for h in hosts) + "})"


class CloudflareDNS:
    def __init__(self, token: str, zone_id: str, client: Optional[httpx.Client] = None):
        self.zone_id = zone_id
        self.client = client or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def _req(self, method: str, path: str, **kw) -> Dict[str, Any]:
        r = self.client.request(method, f"{API}{path}", headers=self.headers, **kw)
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code >= 400 or not body.get("success", False):
            errores = "; ".join(e.get("message", "") for e in body.get("errors", [])) or f"HTTP {r.status_code}"
            raise PermissionError(errores) if r.status_code in (401, 403) else RuntimeError(errores)
        return body

    def upsert_cname(self, host: str, destino: str, proxied: bool) -> Dict[str, Any]:
        """Crea el CNAME o actualiza el existente; no toca registros de otro tipo."""
        existentes = self._req("GET", f"/zones/{self.zone_id}/dns_records", params={"name": host}).get("result", [])
        otros = [r for r in existentes if r.get("type") != "CNAME"]
        if otros:
            raise RuntimeError(f"{host} ya tiene un registro {otros[0].get('type')}: revísalo a mano")
        datos = {"type": "CNAME", "name": host, "content": destino, "proxied": proxied, "ttl": 1,
                 "comment": "Alta automática (praxia onboard)"}
        if existentes:
            rec = existentes[0]
            # Si ya apunta a otro destino de Vercel (p. ej. xxx.vercel-dns-017.com), se respeta.
            if "vercel-dns" in str(rec.get("content", "")):
                datos["content"] = rec["content"]
            if rec.get("content") == datos["content"] and rec.get("proxied") == proxied:
                return {"accion": "sin_cambios", "id": rec.get("id")}
            r = self._req("PATCH", f"/zones/{self.zone_id}/dns_records/{rec['id']}", json=datos)
            return {"accion": "actualizado", "id": r["result"]["id"]}
        r = self._req("POST", f"/zones/{self.zone_id}/dns_records", json=datos)
        return {"accion": "creado", "id": r["result"]["id"]}

    def anadir_a_noindex(self, host: str) -> Dict[str, Any]:
        """Añade el host a la regla «noindex subdominios apps» de transformación de respuestas."""
        fase = "http_response_headers_transform"
        rs = self._req("GET", f"/zones/{self.zone_id}/rulesets/phases/{fase}/entrypoint")["result"]
        regla = next((r for r in rs.get("rules", []) if r.get("description") == REGLA_NOINDEX), None)
        if not regla:
            raise RuntimeError(f"No existe la regla «{REGLA_NOINDEX}» en Cloudflare")
        hosts = _hosts_de_expresion(regla.get("expression", ""))
        if host in hosts:
            return {"accion": "ya_estaba"}
        nueva = {k: regla[k] for k in ("action", "action_parameters", "description", "enabled") if k in regla}
        nueva["expression"] = _expresion_con_hosts(hosts + [host])
        self._req("PATCH", f"/zones/{self.zone_id}/rulesets/{rs['id']}/rules/{regla['id']}", json=nueva)
        return {"accion": "anadido", "hosts": hosts + [host]}


def configurar_dns(
    host: str,
    visibilidad: str = "publica",
    env: Optional[Dict[str, str]] = None,
    env_local: Optional[Path] = None,
    destino: str = DESTINO_VERCEL,
    dry_run: bool = False,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Registro DNS en Cloudflare + noindex si es una app. Nunca lanza: devuelve avisos."""
    if visibilidad not in VISIBILIDADES:
        raise ValueError(f"visibilidad debe ser una de {VISIBILIDADES}")
    host = host.lower().rstrip(".")
    proxied = usar_proxy(host)
    res: Dict[str, Any] = {"host": host, "proxied": proxied, "visibilidad": visibilidad, "avisos": []}
    if not proxied:
        res["avisos"].append(
            f"{host} tiene más de un nivel bajo {ZONA}: va sin proxy porque el certificado universal "
            "de Cloudflare no lo cubre (Vercel pone su propio certificado)."
        )
    if dry_run:
        res["dry_run"] = True
        return res

    claves = leer_claves(env if env is not None else {}, env_local)
    if not all(claves.values()):
        res["avisos"].append("Faltan CLOUDFLARE_API_TOKEN / CLOUDFLARE_ZONE_ID: crea el CNAME a mano en Cloudflare.")
        return res
    cf = CloudflareDNS(claves["CLOUDFLARE_API_TOKEN"], claves["CLOUDFLARE_ZONE_ID"], client=client)
    try:
        res["dns"] = cf.upsert_cname(host, destino, proxied)
    except PermissionError as e:
        res["avisos"].append(
            f"Cloudflare rechaza el token ({e}): necesita el permiso Zona → DNS: Editar en {ZONA} "
            "(CLOUDFLARE_DNS_API_TOKEN en web/.env.local). Mientras tanto, crea el CNAME a mano con la nube naranja."
        )
        return res
    except (RuntimeError, httpx.HTTPError) as e:
        res["avisos"].append(f"No se pudo crear el DNS en Cloudflare: {e}")
        return res

    if visibilidad == "app":
        try:
            res["noindex"] = cf.anadir_a_noindex(host)
        except PermissionError:
            res["avisos"].append(
                f"El token no tiene permiso sobre las reglas: añade {host} a mano a la regla «{REGLA_NOINDEX}» "
                "(Cloudflare → Reglas → Transformación de encabezados de respuesta)."
            )
        except (RuntimeError, httpx.HTTPError) as e:
            res["avisos"].append(f"No se pudo añadir {host} a «{REGLA_NOINDEX}»: {e}")
    return res
