"""Registro DNS en Cloudflare del onboarding, contra una API simulada (httpx.MockTransport)."""
import json

import httpx
import pytest

from backend.orchestration.cloudflare_dns import (
    REGLA_NOINDEX,
    configurar_dns,
    leer_claves,
    niveles_bajo_zona,
    usar_proxy,
)

ENV = {"CLOUDFLARE_API_TOKEN": "tok", "CLOUDFLARE_ZONE_ID": "zona"}


class FakeCF:
    """Cloudflare mínimo: registros DNS y la regla de noindex."""

    def __init__(self, registros=None, hosts_regla=None, reglas_prohibidas=False):
        self.registros = list(registros or [])
        self.hosts = list(hosts_regla or ["core.praxialabs.com"])
        self.reglas_prohibidas = reglas_prohibidas
        self.llamadas = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.llamadas.append((req.method, req.url.path))
        ok = lambda result: httpx.Response(200, json={"success": True, "result": result})
        path = req.url.path
        if path.endswith("/dns_records") and req.method == "GET":
            return ok([r for r in self.registros if r["name"] == req.url.params["name"]])
        if path.endswith("/dns_records") and req.method == "POST":
            rec = {**json.loads(req.content), "id": f"r{len(self.registros) + 1}"}
            self.registros.append(rec)
            return ok(rec)
        if "/dns_records/" in path and req.method == "PATCH":
            rid = path.rsplit("/", 1)[1]
            rec = next(r for r in self.registros if r["id"] == rid)
            rec.update(json.loads(req.content))
            return ok(rec)
        if "/rulesets/" in path:
            if self.reglas_prohibidas:
                return httpx.Response(403, json={"success": False, "errors": [{"message": "Authentication error"}]})
            if req.method == "GET":
                expr = "(http.host in {" + " ".join(f'"{h}"' for h in self.hosts) + "})"
                return ok({"id": "rs1", "rules": [{"id": "ru1", "description": REGLA_NOINDEX, "expression": expr,
                                                   "action": "rewrite", "enabled": True,
                                                   "action_parameters": {"headers": {}}}]})
            nuevo = json.loads(req.content)["expression"]
            self.hosts = [h.strip('"') for h in nuevo.split("{")[1].rstrip("})").split()]
            return ok({"id": "rs1"})
        return httpx.Response(404, json={"success": False, "errors": [{"message": "no encontrado"}]})


def cliente(fake):
    return httpx.Client(transport=httpx.MockTransport(fake))


def test_niveles_y_proxy():
    assert niveles_bajo_zona("marketingia.praxialabs.com") == 1
    assert niveles_bajo_zona("www.marketingia.praxialabs.com") == 2
    assert usar_proxy("marketingia.praxialabs.com") is True
    # El certificado universal (*.praxialabs.com) no cubre dos niveles: sin proxy.
    assert usar_proxy("www.marketingia.praxialabs.com") is False
    with pytest.raises(ValueError):
        niveles_bajo_zona("ejemplo.com")


def test_publica_crea_cname_con_proxy_y_no_toca_noindex():
    fake = FakeCF()
    res = configurar_dns("nuevo.praxialabs.com", "publica", env=ENV, client=cliente(fake))
    assert res["dns"]["accion"] == "creado"
    rec = fake.registros[0]
    assert rec["type"] == "CNAME" and rec["proxied"] is True and rec["content"] == "cname.vercel-dns.com"
    assert not any("/rulesets/" in p for _, p in fake.llamadas)
    assert res["avisos"] == []


def test_dos_niveles_va_sin_proxy_y_lo_avisa():
    fake = FakeCF()
    res = configurar_dns("www.nuevo.praxialabs.com", "publica", env=ENV, client=cliente(fake))
    assert fake.registros[0]["proxied"] is False
    assert any("certificado universal" in a for a in res["avisos"])


def test_existente_de_vercel_conserva_su_destino_y_activa_proxy():
    fake = FakeCF(registros=[{"id": "r1", "type": "CNAME", "name": "mkt.praxialabs.com",
                              "content": "abc.vercel-dns-017.com", "proxied": False}])
    res = configurar_dns("mkt.praxialabs.com", "publica", env=ENV, client=cliente(fake))
    assert res["dns"]["accion"] == "actualizado"
    assert fake.registros[0]["content"] == "abc.vercel-dns-017.com"
    assert fake.registros[0]["proxied"] is True


def test_no_pisa_un_registro_de_otro_tipo():
    fake = FakeCF(registros=[{"id": "r1", "type": "A", "name": "x.praxialabs.com", "content": "1.2.3.4"}])
    res = configurar_dns("x.praxialabs.com", "publica", env=ENV, client=cliente(fake))
    assert "dns" not in res
    assert any("registro A" in a for a in res["avisos"])
    assert fake.registros[0]["content"] == "1.2.3.4"


def test_app_se_anade_a_la_regla_noindex():
    fake = FakeCF()
    res = configurar_dns("panel.praxialabs.com", "app", env=ENV, client=cliente(fake))
    assert res["noindex"]["accion"] == "anadido"
    assert fake.hosts == ["core.praxialabs.com", "panel.praxialabs.com"]


def test_app_sin_permiso_de_reglas_avisa_para_hacerlo_a_mano():
    fake = FakeCF(reglas_prohibidas=True)
    res = configurar_dns("panel.praxialabs.com", "app", env=ENV, client=cliente(fake))
    assert res["dns"]["accion"] == "creado"
    assert any("a mano" in a and REGLA_NOINDEX in a for a in res["avisos"])


def test_dry_run_y_sin_claves_no_llaman_a_cloudflare():
    fake = FakeCF()
    assert configurar_dns("a.praxialabs.com", env=ENV, dry_run=True, client=cliente(fake))["dry_run"] is True
    sin = configurar_dns("a.praxialabs.com", env={}, client=cliente(fake))
    assert any("Faltan CLOUDFLARE_API_TOKEN" in a for a in sin["avisos"])
    assert fake.llamadas == []


def test_leer_claves_usa_env_local_como_respaldo(tmp_path):
    f = tmp_path / ".env.local"
    f.write_text('CLOUDFLARE_API_TOKEN="t1"\nexport CLOUDFLARE_ZONE_ID=z1\n# CLOUDFLARE_API_TOKEN=viejo\n')
    assert leer_claves({}, f) == {"CLOUDFLARE_API_TOKEN": "t1", "CLOUDFLARE_ZONE_ID": "z1"}
    assert leer_claves({"CLOUDFLARE_API_TOKEN": "env"}, f)["CLOUDFLARE_API_TOKEN"] == "env"
    # El token específico de DNS manda sobre el genérico.
    f.write_text("CLOUDFLARE_API_TOKEN=gen\nCLOUDFLARE_DNS_API_TOKEN=dns\nCLOUDFLARE_ZONE_ID=z1\n")
    assert leer_claves({}, f)["CLOUDFLARE_API_TOKEN"] == "dns"


def test_token_sin_permiso_de_dns_lo_explica():
    def prohibido(req):
        return httpx.Response(403, json={"success": False, "errors": [{"message": "Authentication error"}]})
    res = configurar_dns("a.praxialabs.com", env=ENV, client=httpx.Client(transport=httpx.MockTransport(prohibido)))
    assert "dns" not in res
    assert any("DNS: Editar" in a for a in res["avisos"])


def test_registro_ya_correcto_no_se_reescribe():
    fake = FakeCF(registros=[{"id": "r1", "type": "CNAME", "name": "mkt.praxialabs.com",
                              "content": "abc.vercel-dns-017.com", "proxied": True}])
    res = configurar_dns("mkt.praxialabs.com", "publica", env=ENV, client=cliente(fake))
    assert res["dns"]["accion"] == "sin_cambios"
    assert [m for m, _ in fake.llamadas] == ["GET"]
