import os
import io
import re
import json
import shutil
import secrets
import threading
from pathlib import Path
import datetime as _dt
import jwt
import bcrypt
import mercadopago
import psycopg2
import psycopg2.extras
import requests as req_ext
from datetime import datetime, timedelta
from functools import wraps
from flask import Flask, request, jsonify, render_template, Response, session, redirect, send_file, abort
from werkzeug.middleware.proxy_fix import ProxyFix
from PIL import Image, ImageOps
from flask_cors import CORS
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
import seo_paginas

app = Flask(__name__)
CORS(app)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config["MAX_CONTENT_LENGTH"] = 12 * 1024 * 1024  # limite de upload (12 MB)
app.secret_key = os.environ.get("SECRET_KEY", "troca-isso")
app.config["SESSION_COOKIE_SECURE"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# ─── CONFIG VIA ENV ───────────────────────────────────────────────────────────
DB_URL       = os.environ["DATABASE_URL"]        # postgresql://user:pass@host:port/db
JWT_SECRET   = os.environ["JWT_SECRET"]          # string aleatória segura
MP_TOKEN     = os.environ["MP_ACCESS_TOKEN"]     # Access Token do Mercado Pago
GROQ_KEY     = os.environ["GROQ_API_KEY"]        # Chave da Groq
GROQ_MODEL   = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")  # trocar sem deploy: variável GROQ_MODEL

# ─── HELPERS ──────────────────────────────────────────────────────────────────
def get_db():
    conn = psycopg2.connect(DB_URL, cursor_factory=psycopg2.extras.RealDictCursor)
    return conn

def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return jsonify({"erro": "Token ausente"}), 401
        try:
            payload = jwt.decode(auth.split(" ")[1], JWT_SECRET, algorithms=["HS256"])
        except jwt.ExpiredSignatureError:
            return jsonify({"erro": "Token expirado"}), 401
        except jwt.InvalidTokenError:
            return jsonify({"erro": "Token inválido"}), 401
        request.admin_id = payload["id"]
        return f(*args, **kwargs)
    return decorated

# ─── AUTH / ADMIN ─────────────────────────────────────────────────────────────
# ─── MÍDIA / UPLOAD (volume /data/uploads) ───────────────────────────────────
# Dokploy: monte um volume em /data. Imagens ficam em /data/uploads/<hex16>.webp
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def _data_dir():
    d = Path(os.environ.get("DATA_DIR", "/data"))
    try:
        d.mkdir(parents=True, exist_ok=True)
        if os.access(d, os.W_OK):
            return d
    except OSError:
        pass
    d = Path(BASE_DIR) / "data"          # fallback local (sem volume)
    d.mkdir(exist_ok=True)
    return d

DATA   = _data_dir()
UP     = DATA / "uploads"
CACHE  = UP / "cache"
CACHE.mkdir(parents=True, exist_ok=True)

PUBLIC_URL = os.environ.get("PUBLIC_URL", "").strip().rstrip("/")   # ex.: https://leanttro.com
MAX_PIXELS = 40_000_000          # recusa imagens gigantes (protege a RAM)
LADO_MAX   = {"icone": 256}      # demais: 1600px
LADO_PADRAO = 1600
LARGURAS   = (320, 480, 640, 960, 1280)   # variantes geradas sob demanda (cache em disco)
NOME_RE    = re.compile(r"^[a-f0-9]{16}\.webp$")
MIDIA_RE   = re.compile(r"/midia/([a-f0-9]{16}\.webp)")
_img_lock  = threading.Semaphore(2)       # no máx. 2 processamentos de imagem simultâneos

def _salvar_upload(stream, lado):
    """Reduz, converte para WEBP e grava em /data/uploads. Retorna o nome do arquivo ou None."""
    with _img_lock:
        try:
            with Image.open(stream) as im:
                if im.width * im.height > MAX_PIXELS:
                    return None
                if im.format == "JPEG":
                    im.draft("RGB", (lado, lado))       # decodifica já reduzido: bem menos RAM
                img = ImageOps.exif_transpose(im)
                tem_alfa = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
                img = img.convert("RGBA" if tem_alfa else "RGB")
                img.thumbnail((lado, lado), Image.LANCZOS)
                nome = secrets.token_hex(8) + ".webp"
                tmp = UP / (nome + ".tmp")
                img.save(tmp, "WEBP", quality=82, method=4)
                os.replace(tmp, UP / nome)
                return nome
        except Exception:
            return None

def _apagar_midia(url):
    m = MIDIA_RE.search(url or "")
    if not m:
        return
    nome = m.group(1)
    (UP / nome).unlink(missing_ok=True)
    for f in CACHE.glob(nome[:-5] + "-*.webp"):
        f.unlink(missing_ok=True)

def _trocou(velha, nova):
    """Se a imagem foi trocada/removida, apaga a antiga do volume (evita lixo)."""
    if velha and velha != (nova or ""):
        _apagar_midia(velha)

def _url_antiga(cur, tabela, coluna, id):
    cur.execute("SELECT %s AS v FROM %s WHERE id = %%s" % (coluna, tabela), (id,))
    r = cur.fetchone()
    return r["v"] if r else None

def _base_url():
    if PUBLIC_URL:
        return PUBLIC_URL
    u = request.url_root.rstrip("/")
    if u.startswith("http://") and "localhost" not in u and "127.0.0.1" not in u:
        u = "https://" + u[7:]
    return u

@app.route("/midia/<nome>")
def midia(nome):
    if not NOME_RE.match(nome):
        abort(404)
    p = UP / nome
    if not p.is_file():
        abort(404)
    w = request.args.get("w", type=int)
    if w:
        alvo = next((x for x in LARGURAS if x >= w), None)
        if alvo:
            v = CACHE / ("%s-%d.webp" % (nome[:-5], alvo))
            if not v.exists():
                with _img_lock:
                    with Image.open(p) as im:
                        if im.width > alvo:
                            im = im.resize((alvo, max(1, int(im.height * alvo / im.width))), Image.LANCZOS)
                            tmp = v.with_name(v.name + "." + secrets.token_hex(3) + ".tmp")
                            im.save(tmp, "WEBP", quality=80, method=4)
                            os.replace(tmp, v)
            if v.exists():
                p = v
    r = send_file(p, mimetype="image/webp", conditional=True, max_age=31536000)
    r.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return r

@app.route("/admin/upload", methods=["POST"])
@token_required
def admin_upload():
    arq = request.files.get("arquivo")
    if not arq or not arq.filename:
        return jsonify({"erro": "Nenhum arquivo enviado"}), 400
    lado = LADO_MAX.get(request.form.get("tipo", ""), LADO_PADRAO)
    nome = _salvar_upload(arq.stream, lado)
    if not nome:
        return jsonify({"erro": "Arquivo inválido. Envie JPG, PNG, WEBP ou GIF (até 12 MB)."}), 400
    return jsonify({"url": _base_url() + "/midia/" + nome, "nome": nome}), 201

@app.route("/admin/midia/limpar", methods=["POST"])
@token_required
def limpar_midia():
    """Remove arquivos do volume que nenhum registro usa mais (com mais de 24h).
    Por padrão só simula; passe ?apagar=1 para apagar de verdade."""
    consultas = [
        "SELECT r.m[1] AS n FROM produtos t, regexp_matches(coalesce(t.imagem_url,'')||' '||coalesce(t.descricao,''), '/midia/([a-f0-9]{16})[.]webp', 'g') AS r(m)",
        "SELECT r.m[1] AS n FROM hub_negocios t, regexp_matches(coalesce(t.foto_url,'')||' '||coalesce(t.descricao,''), '/midia/([a-f0-9]{16})[.]webp', 'g') AS r(m)",
        "SELECT r.m[1] AS n FROM hub_categorias t, regexp_matches(coalesce(t.icone_url,''), '/midia/([a-f0-9]{16})[.]webp', 'g') AS r(m)",
        "SELECT r.m[1] AS n FROM blog_posts t, regexp_matches(coalesce(t.imagem_url,'')||' '||coalesce(t.resumo,'')||' '||coalesce(t.conteudo,''), '/midia/([a-f0-9]{16})[.]webp', 'g') AS r(m)",
    ]
    consultas += [
        "SELECT r.m[1] AS n FROM rs_artes t, regexp_matches(coalesce(t.imagem_url,''), '/midia/([a-f0-9]{16})[.]webp', 'g') AS r(m)",
        "SELECT r.m[1] AS n FROM rs_config t, regexp_matches(coalesce(t.valor,''), '/midia/([a-f0-9]{16})[.]webp', 'g') AS r(m)",
        "SELECT r.m[1] AS n FROM po_config t, regexp_matches(coalesce(t.valor,''), '/midia/([a-f0-9]{16})[.]webp', 'g') AS r(m)",
    ]
    usados = set()
    try:
        _rs_init()
        _po_init()
        conn = get_db(); cur = conn.cursor()
        for q in consultas:
            cur.execute(q)
            usados.update(r["n"] for r in cur.fetchall())
        cur.close(); conn.close()
    except Exception as e:
        return jsonify({"erro": "Não foi possível varrer o banco; nada foi apagado.", "detalhe": str(e)}), 500
    import time as _t
    limite = _t.time() - 86400
    orfas, liberado = [], 0
    for f in UP.glob("*.webp"):
        if f.stem in usados or f.stat().st_mtime > limite:
            continue
        orfas.append(f.name); liberado += f.stat().st_size
        if request.args.get("apagar") == "1":
            _apagar_midia("/midia/" + f.name)
    return jsonify({"orfas": len(orfas), "bytes": liberado, "apagado": request.args.get("apagar") == "1", "arquivos": orfas[:100]})

@app.route("/admin/login", methods=["POST"])
def admin_login():
    data = request.json
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM admin_usuarios WHERE email = %s", (data.get("email"),))
    user = cur.fetchone()
    cur.close(); conn.close()
    if not user or not bcrypt.checkpw(data.get("senha", "").encode(), user["senha_hash"].encode()):
        return jsonify({"erro": "Credenciais inválidas"}), 401
    token = jwt.encode(
        {"id": user["id"], "exp": datetime.utcnow() + timedelta(hours=12)},
        JWT_SECRET, algorithm="HS256"
    )
    return jsonify({"token": token, "nome": user["nome"]})

@app.route("/admin/me", methods=["GET"])
@token_required
def admin_me():
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, nome, email, ultimo_acesso FROM admin_usuarios WHERE id = %s", (request.admin_id,))
    user = cur.fetchone()
    cur.close(); conn.close()
    return jsonify(user)

# ─── PRODUTOS (API) ───────────────────────────────────────────────────────────
@app.route("/api/produtos", methods=["GET"])
def listar_produtos():
    tipo     = request.args.get("tipo")
    categoria = request.args.get("categoria")
    conn = get_db(); cur = conn.cursor()
    filters = ["ativo = true"]
    params  = []
    if tipo:
        filters.append("tipo = %s")
        params.append(tipo)
    if categoria:
        filters.append("categoria = %s")
        params.append(categoria)
    where = " AND ".join(filters)
    cur.execute(f"SELECT * FROM produtos WHERE {where} ORDER BY destaque DESC, id DESC", params)
    produtos = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(produtos))

@app.route("/api/produtos/<slug>", methods=["GET"])
def detalhe_produto(slug):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM produtos WHERE slug = %s AND ativo = true", (slug,))
    produto = cur.fetchone()
    cur.close(); conn.close()
    if not produto:
        return jsonify({"erro": "Produto não encontrado"}), 404
    return jsonify(produto)

@app.route("/admin/produtos", methods=["POST"])
@token_required
def criar_produto():
    d = request.json
    preco = d.get("preco")
    preco = float(preco) if preco not in (None, "", "null") else 0.0
    preco_json = d.get("preco_json")
    if preco_json is not None and not isinstance(preco_json, str):
        preco_json = json.dumps(preco_json)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO produtos (nome, slug, descricao, categoria, preco, preco_json, arquivo_url, imagem_url, ativo, destaque, tipo)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (d["nome"], d["slug"], d.get("descricao"), d.get("categoria"), preco, preco_json,
          d.get("arquivo_url"), d.get("imagem_url"), d.get("ativo", True), d.get("destaque", False),
          d.get("tipo", "loja")))
    novo_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return jsonify({"id": novo_id}), 201

@app.route("/admin/produtos/<int:id>", methods=["PUT"])
@token_required
def editar_produto(id):
    d = request.json
    preco = d.get("preco")
    preco = float(preco) if preco not in (None, "", "null") else 0.0
    preco_json = d.get("preco_json")
    if preco_json is not None and not isinstance(preco_json, str):
        preco_json = json.dumps(preco_json)
    conn = get_db(); cur = conn.cursor()
    _velha = _url_antiga(cur, "produtos", "imagem_url", id)
    cur.execute("""
        UPDATE produtos SET nome=%s, slug=%s, descricao=%s, categoria=%s, preco=%s, preco_json=%s,
        arquivo_url=%s, imagem_url=%s, ativo=%s, destaque=%s, tipo=%s, updated_em=now()
        WHERE id=%s
    """, (d["nome"], d["slug"], d.get("descricao"), d.get("categoria"), preco, preco_json,
          d.get("arquivo_url"), d.get("imagem_url"), d.get("ativo", True), d.get("destaque", False),
          d.get("tipo", "loja"), id))
    conn.commit(); cur.close(); conn.close()
    _trocou(_velha, d.get("imagem_url"))
    return jsonify({"ok": True})

@app.route("/admin/produtos/<int:id>", methods=["DELETE"])
@token_required
def deletar_produto(id):
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE produtos SET ativo = false WHERE id = %s", (id,))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

# ─── LEADS ────────────────────────────────────────────────────────────────────
import re as _re
import time as _time
_LEAD_HITS = {}   # ip -> [timestamps] (limite simples em memória)

def _tel_valido(t):
    """Aceita celular/fixo BR (com ou sem +55). Recusa DDD inválido e números repetidos."""
    d = _re.sub(r"\D", "", t or "")
    if d.startswith("55") and len(d) in (12, 13):
        d = d[2:]
    if len(d) not in (10, 11):
        return None
    if d[0] == "0" or d[1] == "0":                      # DDD inválido
        return None
    num = d[2:]
    if len(set(num)) <= 2:                              # 99999999, 12121212...
        return None
    if len(num) == 9 and num[0] != "9":                 # celular começa com 9
        return None
    if len(num) == 8 and num[0] not in "2345":          # fixo começa 2-5
        return None
    return d

@app.route("/leads", methods=["POST"])
def capturar_lead():
    d = request.get_json(silent=True) or {}

    # honeypot: se algum campo escondido vier preenchido, finge sucesso e descarta
    if d.get("website") or d.get("hp") or d.get("_gotcha") or d.get("site_comercial"):
        return jsonify({"id": 0}), 201

    # limite por IP: 5 envios por hora
    ip = (request.headers.get("X-Forwarded-For", request.remote_addr) or "").split(",")[0].strip()
    agora = _time.time()
    hits = [t for t in _LEAD_HITS.get(ip, []) if agora - t < 3600]
    if len(hits) >= 5:
        return jsonify({"erro": "Muitas tentativas. Tente novamente mais tarde."}), 429
    hits.append(agora); _LEAD_HITS[ip] = hits

    nome = str(d.get("nome") or "").strip()[:120]
    if len(_re.findall(r"[A-Za-zÀ-ÿ]", nome)) < 2:
        return jsonify({"erro": "Informe seu nome."}), 400

    tel = _tel_valido(str(d.get("telefone") or ""))
    if not tel:
        return jsonify({"erro": "Informe um WhatsApp válido com DDD."}), 400

    email = str(d.get("email") or "").strip()[:160]
    empresa = str(d.get("empresa") or "").strip()[:160]
    interesse = str(d.get("interesse") or "").strip()[:160]
    _mig()
    at = _attrib(d)
    dados = _dados_extra(d, at["extra"])
    consent = d.get("consentimento") is True

    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO leads (nome, email, telefone, empresa, origem, interesse, status,
                           pagina, formulario, utm_source, utm_medium, utm_campaign, gclid, consentimento, dados)
        VALUES (%s,%s,%s,%s,%s,%s,'novo',%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (nome, email, tel, empresa, at["origem"], interesse,
          at["pagina"], at["formulario"] or "site", at["utm_source"], at["utm_medium"],
          at["utm_campaign"], at["gclid"], consent, _Json(dados)))
    novo_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return jsonify({"id": novo_id}), 201

@app.route("/admin/leads", methods=["GET"])
@token_required
def listar_leads():
    _mig()
    status = request.args.get("status")
    conn = get_db(); cur = conn.cursor()
    if status:
        cur.execute("SELECT * FROM leads WHERE status = %s ORDER BY criado_em DESC", (status,))
    else:
        cur.execute("SELECT * FROM leads ORDER BY criado_em DESC")
    leads = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(leads))

@app.route("/admin/leads/<int:id>", methods=["PUT"])
@token_required
def editar_lead(id):
    d = request.json
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        UPDATE leads SET status=%s, obs=%s WHERE id=%s
    """, (d.get("status"), d.get("obs"), id))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

# ─── ADS.TXT (AdSense) ────────────────────────────────────────────────────────
@app.route("/ads.txt")
def ads_txt():
    return Response("google.com, pub-7617881885143728, DIRECT, f08c47fec0942fa0\n", mimetype="text/plain")

# ─── ROBOTS.TXT ───────────────────────────────────────────────────────────────
@app.route("/robots.txt")
def robots_txt():
    base = os.environ.get("BASE_URL", "https://www.leanttro.com").rstrip("/")
    txt = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Allow: /api/blog\n"
        "Disallow: /api/\n"
        "Disallow: /webhook/\n"
        "Disallow: /pedidos\n"
        "\n"
        f"Sitemap: {base}/sitemap.xml\n"
    )
    return Response(txt, mimetype="text/plain")

# ─── SEO PROGRAMÁTICO (/servicos, /admin/seo) ─────────────────────────────────
_seo_sitemap_urls = seo_paginas.init_seo(app, get_db, token_required, _base_url)

# ─── REDES SOCIAIS: página pública, cases e admin ────────────────────────────
from psycopg2 import errors as _pgerr
import unicodedata

_rs_lock  = threading.Lock()
_rs_ready = False
_rs_cache = {"data": None, "t": 0.0}

_UNS = "https://images.unsplash.com/"
RS_DEFAULTS = {
    "hero_1_img": _UNS + "photo-1600607687939-ce8a6c25118c?auto=format&fit=crop&w=500&q=85", "hero_1_label": "Seu novo imóvel está aqui.",
    "hero_2_img": _UNS + "photo-1616394584738-fc6e612e71b9?auto=format&fit=crop&w=500&q=85", "hero_2_label": "Tratamentos faciais",
    "hero_3_img": _UNS + "photo-1621905251189-08b45d6a269e?auto=format&fit=crop&w=500&q=85", "hero_3_label": "Serviços especializados",
    "hero_4_img": _UNS + "photo-1549465220-1a8b9238cd48?auto=format&fit=crop&w=500&q=85",   "hero_4_label": "Presentes especiais",
    "phone_img":  _UNS + "photo-1568901346375-23c9450c58cd?auto=format&fit=crop&w=700&q=85", "phone_texto": "Hambúrguer gourmet",
    "cta_imagem": _UNS + "photo-1611162617474-5b21e879e113?auto=format&fit=crop&w=1000&q=85",
    "whatsapp": "", "preco_10": "", "preco_15": "",
    "seo_titulo": "Artes para Redes Sociais | Leanttro",
    "seo_desc": "Artes profissionais para o Instagram da sua empresa. Escolha o pacote de 10 ou 15 artes e veja cases reais de clientes.",
}
RS_KEYS = set(RS_DEFAULTS)
RS_LIMITE = {"seo_desc": 300, "seo_titulo": 120, "hero_1_label": 60, "hero_2_label": 60, "hero_3_label": 60,
             "hero_4_label": 60, "phone_texto": 40, "preco_10": 30, "preco_15": 30}

def _rs_init():
    """Cria as tabelas na primeira vez (idempotente) — não precisa rodar SQL na mão."""
    global _rs_ready
    if _rs_ready:
        return
    with _rs_lock:
        if _rs_ready:
            return
        conn = get_db(); cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS rs_config (chave TEXT PRIMARY KEY, valor TEXT NOT NULL DEFAULT '')")
        cur.execute("""CREATE TABLE IF NOT EXISTS rs_clientes (
            id SERIAL PRIMARY KEY, slug TEXT UNIQUE NOT NULL, nome TEXT NOT NULL,
            segmento TEXT DEFAULT '', titulo TEXT DEFAULT '', descricao TEXT DEFAULT '',
            ordem INT DEFAULT 0, ativo BOOLEAN DEFAULT TRUE,
            criado_em TIMESTAMP DEFAULT NOW(), atualizado_em TIMESTAMP DEFAULT NOW())""")
        cur.execute("""CREATE TABLE IF NOT EXISTS rs_artes (
            id SERIAL PRIMARY KEY, cliente_id INT NOT NULL REFERENCES rs_clientes(id) ON DELETE CASCADE,
            imagem_url TEXT NOT NULL, legenda TEXT DEFAULT '', ordem INT DEFAULT 0)""")
        cur.execute("CREATE INDEX IF NOT EXISTS rs_artes_cliente ON rs_artes (cliente_id, ordem)")
        conn.commit(); cur.close(); conn.close()
        _rs_ready = True

def _rs_slug(txt):
    t = unicodedata.normalize("NFKD", txt or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-zA-Z0-9]+", "-", t).strip("-").lower()[:60]

def _rs_url_ok(u):
    u = (u or "").strip()
    return u if (re.match(r"^(https?://|/)", u) and len(u) <= 500) else ""

def _rs_base():
    return os.environ.get("BASE_URL", "https://www.leanttro.com").rstrip("/")

def _rs_abs(u):
    if not u:
        return ""
    return u if u.startswith("http") else _rs_base() + (u if u.startswith("/") else "/" + u)

def _rs_img(url, w):
    """/midia/x.webp -> /midia/x.webp?w=<bucket> (versão leve, em cache no disco)."""
    if url and "/midia/" in url and "?" not in url:
        return "%s?w=%d" % (url, w)
    return url

def _rs_srcset(url, widths):
    if not (url and "/midia/" in url and "?" not in url):
        return ""
    return ", ".join("%s?w=%d %dw" % (url, w, w) for w in widths)

app.jinja_env.globals.update(rs_img=_rs_img, rs_srcset=_rs_srcset)

def _rs_config_efetiva(cur):
    cfg = dict(RS_DEFAULTS)
    cur.execute("SELECT chave, valor FROM rs_config")
    for r in cur.fetchall():
        if r["chave"] in RS_KEYS and r["valor"] != "":
            cfg[r["chave"]] = r["valor"]
    return cfg

def _rs_invalidar():
    _rs_cache["data"] = None

def _rs_publico():
    """Config + clientes ativos com artes. Cache de 5 min em memória (limpo a cada edição no painel)."""
    c = _rs_cache
    if c["data"] is not None and _time.time() - c["t"] < 300:
        return c["data"]
    _rs_init()
    conn = get_db(); cur = conn.cursor()
    try:
        cfg = _rs_config_efetiva(cur)
        cur.execute("SELECT id, slug, nome, segmento, titulo, descricao FROM rs_clientes WHERE ativo ORDER BY ordem, id")
        clientes = cur.fetchall()
        artes = {}
        if clientes:
            cur.execute("SELECT cliente_id, imagem_url, legenda FROM rs_artes WHERE cliente_id = ANY(%s) ORDER BY cliente_id, ordem, id",
                        ([x["id"] for x in clientes],))
            for a in cur.fetchall():
                artes.setdefault(a["cliente_id"], []).append(dict(a))
    finally:
        cur.close(); conn.close()
    lista = []
    for cl in clientes:
        cl = dict(cl); cl["artes"] = artes.get(cl["id"], [])
        if cl["artes"]:
            lista.append(cl)
    c["data"] = {"cfg": cfg, "clientes": lista}; c["t"] = _time.time()
    return c["data"]

@app.route("/redes-sociais")
def pagina_redes_sociais():
    d = _rs_publico(); cfg = d["cfg"]; base = _rs_base()
    canonical = base + "/redes-sociais"
    og = d["clientes"][0]["artes"][0]["imagem_url"] if d["clientes"] else cfg["hero_1_img"]
    ld = {"@context": "https://schema.org", "@graph": [
        {"@type": "ProfessionalService", "name": "Leanttro", "url": base, "areaServed": "BR",
         "description": cfg["seo_desc"], "serviceType": "Criação de artes para redes sociais"},
        {"@type": "CollectionPage", "name": cfg["seo_titulo"], "url": canonical,
         "hasPart": [{"@type": "CreativeWork", "name": cl["nome"], "url": "%s/redes-sociais/%s" % (base, cl["slug"])} for cl in d["clientes"]]},
    ]}
    return render_template("redes_sociais.html", cfg=cfg, clientes=d["clientes"], canonical=canonical,
                           og_image=_rs_abs(og), ld=ld)

@app.route("/redes-sociais/<slug>")
def pagina_redes_sociais_case(slug):
    d = _rs_publico(); cfg = d["cfg"]; base = _rs_base()
    cl = next((x for x in d["clientes"] if x["slug"] == slug), None)
    if not cl:
        abort(404)
    outros = [x for x in d["clientes"] if x["slug"] != slug][:6]
    canonical = "%s/redes-sociais/%s" % (base, slug)
    desc = cl["descricao"] or "Case %s: artes profissionais para redes sociais criadas pela Leanttro." % cl["nome"]
    ld = {"@context": "https://schema.org", "@graph": [
        {"@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Leanttro", "item": base},
            {"@type": "ListItem", "position": 2, "name": "Redes sociais", "item": base + "/redes-sociais"},
            {"@type": "ListItem", "position": 3, "name": cl["nome"], "item": canonical}]},
        {"@type": "CreativeWork", "name": "Case %s" % cl["nome"], "description": desc, "url": canonical,
         "about": cl["segmento"] or "Redes sociais", "image": [_rs_abs(a["imagem_url"]) for a in cl["artes"]],
         "creator": {"@type": "Organization", "name": "Leanttro", "url": base}},
    ]}
    return render_template("redes_case.html", cfg=cfg, c=cl, outros=outros, canonical=canonical,
                           og_image=_rs_abs(cl["artes"][0]["imagem_url"]), ld=ld)

# ── admin ──
@app.route("/admin/rs", methods=["GET"])
@token_required
def admin_rs_get():
    _rs_init()
    conn = get_db(); cur = conn.cursor()
    try:
        cfg = _rs_config_efetiva(cur)
        cur.execute("SELECT id, slug, nome, segmento, titulo, descricao, ordem, ativo FROM rs_clientes ORDER BY ordem, id")
        clientes = [dict(x) for x in cur.fetchall()]
        cur.execute("SELECT cliente_id, imagem_url, legenda FROM rs_artes ORDER BY cliente_id, ordem, id")
        por = {}
        for a in cur.fetchall():
            por.setdefault(a["cliente_id"], []).append({"imagem_url": a["imagem_url"], "legenda": a["legenda"]})
        for cl in clientes:
            cl["artes"] = por.get(cl["id"], [])
    finally:
        cur.close(); conn.close()
    return jsonify({"config": cfg, "clientes": clientes})

@app.route("/admin/rs/config", methods=["PUT"])
@token_required
def admin_rs_config():
    d = request.get_json(silent=True) or {}
    _rs_init()
    novos = {}
    for k in RS_KEYS:
        if k not in d:
            continue
        v = str(d[k] or "").strip()
        if k.endswith("_img") or k == "cta_imagem":
            v = _rs_url_ok(v)
        elif k == "whatsapp":
            v = re.sub(r"\D", "", v)[:15]
        else:
            v = v[:RS_LIMITE.get(k, 300)]
        novos[k] = v
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("SELECT chave, valor FROM rs_config")
        antigos = {r["chave"]: r["valor"] for r in cur.fetchall()}
        for k, v in novos.items():
            cur.execute("INSERT INTO rs_config (chave, valor) VALUES (%s, %s) "
                        "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor", (k, v))
        conn.commit()
    finally:
        cur.close(); conn.close()
    for k, v in novos.items():
        _trocou(antigos.get(k), v)
    _rs_invalidar()
    return jsonify({"ok": True})

def _rs_salvar(cid=None):
    d = request.get_json(silent=True) or {}
    nome = str(d.get("nome") or "").strip()[:80]
    if not nome:
        return jsonify({"erro": "Informe o nome do cliente"}), 400
    slug = _rs_slug(d.get("slug") or nome)
    if not slug:
        return jsonify({"erro": "Slug inválido"}), 400
    try:
        ordem = int(d.get("ordem") or 0)
    except (TypeError, ValueError):
        ordem = 0
    campos = (slug, nome, str(d.get("segmento") or "").strip()[:60], str(d.get("titulo") or "").strip()[:120],
              str(d.get("descricao") or "").strip()[:1000], ordem, bool(d.get("ativo", True)))
    artes = []
    for a in (d.get("artes") or [])[:6]:
        if isinstance(a, dict):
            u = _rs_url_ok(a.get("url") or a.get("imagem_url"))
            if u:
                artes.append((u, str(a.get("legenda") or "").strip()[:120]))
    _rs_init()
    conn = get_db(); cur = conn.cursor()
    antigas = []
    try:
        if cid:
            cur.execute("SELECT imagem_url FROM rs_artes WHERE cliente_id = %s", (cid,))
            antigas = [r["imagem_url"] for r in cur.fetchall()]
            cur.execute("UPDATE rs_clientes SET slug=%s, nome=%s, segmento=%s, titulo=%s, descricao=%s, ordem=%s, ativo=%s, "
                        "atualizado_em=NOW() WHERE id=%s RETURNING id", campos + (cid,))
            if not cur.fetchone():
                conn.rollback()
                return jsonify({"erro": "Cliente não encontrado"}), 404
            cur.execute("DELETE FROM rs_artes WHERE cliente_id = %s", (cid,))
        else:
            cur.execute("INSERT INTO rs_clientes (slug, nome, segmento, titulo, descricao, ordem, ativo) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id", campos)
            cid = cur.fetchone()["id"]
        for i, (u, leg) in enumerate(artes):
            cur.execute("INSERT INTO rs_artes (cliente_id, imagem_url, legenda, ordem) VALUES (%s,%s,%s,%s)", (cid, u, leg, i))
        conn.commit()
    except _pgerr.UniqueViolation:
        conn.rollback()
        return jsonify({"erro": "Já existe um cliente com esse slug"}), 409
    finally:
        cur.close(); conn.close()
    novas = {u for u, _ in artes}
    for u in antigas:
        if u not in novas:
            _apagar_midia(u)
    _rs_invalidar()
    return jsonify({"ok": True, "id": cid, "slug": slug})

@app.route("/admin/rs/clientes", methods=["POST"])
@token_required
def admin_rs_criar():
    return _rs_salvar()

@app.route("/admin/rs/clientes/<int:cid>", methods=["PUT"])
@token_required
def admin_rs_editar(cid):
    return _rs_salvar(cid)

@app.route("/admin/rs/clientes/<int:cid>", methods=["DELETE"])
@token_required
def admin_rs_excluir(cid):
    _rs_init()
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("SELECT imagem_url FROM rs_artes WHERE cliente_id = %s", (cid,))
        urls = [r["imagem_url"] for r in cur.fetchall()]
        cur.execute("DELETE FROM rs_clientes WHERE id = %s", (cid,))
        conn.commit()
    finally:
        cur.close(); conn.close()
    for u in urls:
        _apagar_midia(u)
    _rs_invalidar()
    return jsonify({"ok": True})

# ─── POSTAGEM OTIMIZADA: página pública (/postagem-otimizada) e admin ─────────
# Fotos e links dos exemplos ficam na tabela po_config (criada sozinha, sem SQL na mão).
# Os links já existentes entram como valor inicial. Nada aqui apaga dados ou arquivos.
_po_lock  = threading.Lock()
_po_ready = False
_po_cache = {"data": None, "t": 0.0}

PO_EXEMPLOS = [(1, "Apresentação comercial"), (2, "MEI e tecnologia")]
PO_CANAIS   = ["blog", "reels", "youtube", "google", "stories", "pagina"]
PO_DEFAULTS = {"ex%d_%s_%s" % (_n, _c, _t): "" for _n, _ in PO_EXEMPLOS for _c in PO_CANAIS for _t in ("img", "url")}
PO_DEFAULTS.update({
    "hero_img": "",
    "ex1_blog_url":    "https://www.leanttro.com/blog/apresentacao-comercial-profissional",
    "ex1_reels_url":   "https://www.instagram.com/p/DgQsRuOPMWF/",
    "ex1_youtube_url": "https://www.youtube.com/watch?v=6HtR7mSFrFk",
    "ex1_google_url":  "https://share.google/yGNq5UAnDhcJzsZyg",
    "ex1_stories_url": "https://www.instagram.com/leanttro/",
    "ex1_pagina_url":  "https://www.leanttro.com/blog/apresentacao-comercial-profissional",
})
PO_KEYS = set(PO_DEFAULTS)

def _po_init():
    """Cria a tabela na primeira vez e grava os valores iniciais (só onde ainda não existe valor)."""
    global _po_ready
    if _po_ready:
        return
    with _po_lock:
        if _po_ready:
            return
        conn = get_db(); cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS po_config (chave TEXT PRIMARY KEY, valor TEXT NOT NULL DEFAULT '')")
        for k, v in PO_DEFAULTS.items():
            cur.execute("INSERT INTO po_config (chave, valor) VALUES (%s, %s) ON CONFLICT (chave) DO NOTHING", (k, v))
        conn.commit(); cur.close(); conn.close()
        _po_ready = True

def _po_config_efetiva(cur):
    cfg = dict(PO_DEFAULTS)
    cur.execute("SELECT chave, valor FROM po_config")
    for r in cur.fetchall():
        if r["chave"] in PO_KEYS:
            cfg[r["chave"]] = r["valor"]
    return cfg

def _po_publico():
    c = _po_cache
    if c["data"] is not None and _time.time() - c["t"] < 300:
        return c["data"]
    _po_init()
    conn = get_db(); cur = conn.cursor()
    try:
        cfg = _po_config_efetiva(cur)
    finally:
        cur.close(); conn.close()
    c["data"] = cfg; c["t"] = _time.time()
    return cfg

@app.route("/postagem-otimizada")
def pagina_postagem_otimizada():
    cfg = _po_publico()
    canonical = _rs_base() + "/postagem-otimizada"
    og = cfg.get("hero_img") or next((cfg[k] for k in sorted(cfg) if k.endswith("_img") and cfg[k]), "")
    exemplos = [{"n": n, "titulo": t} for n, t in PO_EXEMPLOS]
    return render_template("postagemotimizada.html", cfg=cfg, exemplos=exemplos,
                           canonical=canonical, og_image=_rs_abs(og))

@app.route("/postagemotimizada")
@app.route("/postagemotimizada.html")
def pagina_postagem_otimizada_alias():
    return redirect("/postagem-otimizada", code=301)

@app.route("/admin/po", methods=["GET"])
@token_required
def admin_po_get():
    _po_init()
    conn = get_db(); cur = conn.cursor()
    try:
        cfg = _po_config_efetiva(cur)
    finally:
        cur.close(); conn.close()
    return jsonify({"config": cfg})

@app.route("/admin/po/config", methods=["PUT"])
@token_required
def admin_po_config():
    d = request.get_json(silent=True) or {}
    _po_init()
    novos = {}
    for k in PO_KEYS:
        if k in d:
            novos[k] = _rs_url_ok(str(d[k] or ""))     # só http(s):// ou /midia/...; senão vira vazio
    conn = get_db(); cur = conn.cursor()
    try:
        for k, v in novos.items():
            cur.execute("INSERT INTO po_config (chave, valor) VALUES (%s, %s) "
                        "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor", (k, v))
        conn.commit()
    finally:
        cur.close(); conn.close()
    _po_cache["data"] = None
    return jsonify({"ok": True})

# ─── PÁGINAS ──────────────────────────────────────────────────────────────────
@app.route("/negocio/<slug>")
def pagina_negocio(slug):
    return render_template("negocio.html")

@app.route("/conteudo")
def pagina_conteudo():
    return render_template("conteudo.html")

@app.route("/blog")
def pagina_blog():
    return redirect("/conteudo", code=301)

def _set_meta_content(html, meta_id, valor):
    """Troca o content="" da <meta id="meta_id"> no HTML (o WhatsApp não executa JS, só lê o HTML)."""
    from html import escape as _esc
    return re.sub(
        r'(<meta\b[^>]*\bid="%s"[^>]*\bcontent=")[^"]*(")' % re.escape(meta_id),
        lambda m: m.group(1) + _esc(valor, quote=True) + m.group(2),
        html, count=1)

@app.route("/blog/<slug>")
def pagina_post(slug):
    html = render_template("post.html")
    # Preview de compartilhamento (WhatsApp, Facebook, LinkedIn...): usa a capa e o título do próprio post.
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("SELECT titulo, resumo, imagem_url FROM blog_posts WHERE slug = %s AND publicado = true", (slug,))
        p = cur.fetchone()
        cur.close(); conn.close()
    except Exception:
        p = None
    if not p:
        return html
    titulo = f"{p['titulo']} | Blog Leanttro"
    desc = re.sub(r"\s+", " ", p.get("resumo") or "").strip()
    if len(desc) > 158:
        desc = re.sub(r"\s+\S*$", "", desc[:155]) + "…"
    url = f"https://www.leanttro.com/blog/{slug}"
    html = _set_meta_content(html, "og-title", titulo)
    html = _set_meta_content(html, "tw-title", titulo)
    html = _set_meta_content(html, "og-url", url)
    if desc:
        html = _set_meta_content(html, "og-desc", desc)
        html = _set_meta_content(html, "tw-desc", desc)
    html = _set_meta_content(html, "og-image-alt", p["titulo"])
    img = (p.get("imagem_url") or "").strip()
    if img.startswith("/"):
        img = _base_url() + img
    if img.startswith(("http://", "https://")):
        html = _set_meta_content(html, "og-image", img)
        html = _set_meta_content(html, "tw-image", img)
        ext = img.split("?")[0].rsplit(".", 1)[-1].lower()
        tipo = {"webp": "image/webp", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif"}.get(ext)
        html = re.sub(r'<meta property="og:image:type" content="[^"]*">',
                      f'<meta property="og:image:type" content="{tipo}">' if tipo else "", html, count=1)
    return html

@app.route("/categoria/<slug>")
def pagina_categoria(slug):
    return render_template("categoria.html")

@app.route("/seuhub")
@app.route("/seu-hub")
def pagina_seuhub():
    return redirect("/conteudo", code=301)

@app.route("/portfolio")
def pagina_portfolio():
    return render_template("portfolio.html")

@app.route("/portfolio/<slug>")
def pagina_projeto(slug):
    return render_template("projeto.html")

@app.route("/loja")
def pagina_loja():
    return render_template("loja.html")

@app.route("/loja/<slug>")
def pagina_produto(slug):
    return render_template("produto.html")

@app.route("/termos")
def pagina_termos():
    return render_template("termos.html")

@app.route("/privacidade")
def pagina_privacidade():
    return render_template("privacidade.html")

@app.route("/<bairro_slug>")
def pagina_bairro(bairro_slug):
    # Rotas reservadas que não são bairros
    ROTAS_RESERVADAS = {
        'admin', 'blog', 'loja', 'leads', 'produtos', 'pedidos',
        'hub', 'webhook', 'obrigado', 'erro', 'politica-de-privacidade',
        'termos', 'privacidade', 'entrar', 'minha-conta', 'redefinir-senha', 'favicon.ico',
        'portfolio', 'metricas', 'negocio', 'categoria', 'api',
        'seu-hub', 'seuhub', 'conteudo', 'redes-sociais', 'solucoes-graficas'
    }
    if bairro_slug in ROTAS_RESERVADAS:
        return "Not Found", 404
    return render_template("bairro.html")

# ─── PEDIDOS + MERCADO PAGO ───────────────────────────────────────────────────
@app.route("/pedidos", methods=["POST"])
def criar_pedido():
    d = request.json
    conn = get_db(); cur = conn.cursor()

    # Busca produto
    cur.execute("SELECT * FROM produtos WHERE id = %s AND ativo = true", (d["produto_id"],))
    produto = cur.fetchone()
    if not produto:
        cur.close(); conn.close()
        return jsonify({"erro": "Produto não encontrado"}), 404

    # Cria pedido
    cur.execute("""
        INSERT INTO pedidos (produto_id, lead_id, valor, status)
        VALUES (%s,%s,%s,'pendente') RETURNING id
    """, (produto["id"], d["lead_id"], produto["preco"]))
    pedido_id = cur.fetchone()["id"]
    conn.commit()

    # Gera link Mercado Pago
    sdk = mercadopago.SDK(MP_TOKEN)
    preference = sdk.preference().create({
        "items": [{
            "title": produto["nome"],
            "quantity": 1,
            "unit_price": float(produto["preco"])
        }],
        "external_reference": str(pedido_id),
        "notification_url": os.environ.get("MP_WEBHOOK_URL", ""),
        "back_urls": {
            "success": os.environ.get("MP_SUCCESS_URL", ""),
            "failure": os.environ.get("MP_FAILURE_URL", ""),
        },
        "auto_return": "approved"
    })

    link = preference["response"]["init_point"]
    cur.close(); conn.close()
    return jsonify({"pedido_id": pedido_id, "link_pagamento": link}), 201

@app.route("/webhook/mp", methods=["POST"])
def webhook_mp():
    data = request.json or {}
    if data.get("type") != "payment":
        return jsonify({"ok": True})

    sdk = mercadopago.SDK(MP_TOKEN)
    payment_id = data.get("data", {}).get("id")
    pagamento = sdk.payment().get(payment_id)
    info = pagamento["response"]

    if info.get("status") == "approved":
        pedido_id = int(info.get("external_reference", 0))
        conn = get_db(); cur = conn.cursor()
        cur.execute("""
            UPDATE pedidos SET status='pago', mp_payment_id=%s WHERE id=%s
        """, (str(payment_id), pedido_id))
        conn.commit(); cur.close(); conn.close()

    return jsonify({"ok": True})

@app.route("/admin/pedidos", methods=["GET"])
@token_required
def listar_pedidos():
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT p.*, pr.nome as produto_nome, l.nome as lead_nome, l.email as lead_email
        FROM pedidos p
        JOIN produtos pr ON pr.id = p.produto_id
        JOIN leads l ON l.id = p.lead_id
        ORDER BY p.criado_em DESC
    """)
    pedidos = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(pedidos))

# ─── GERAR HUB COM GROQ (proxy seguro — chave fica no servidor) ───────────────
@app.route("/api/gerar-hub", methods=["POST"])
def gerar_hub():
    d = request.json or {}
    site = d.get("site", "").strip()
    desc = d.get("descricao", "").strip()

    if not site and not desc:
        return jsonify({"erro": "Informe ao menos o site ou a descrição do negócio."}), 400

    prompt = f"""Você é um consultor sênior de SEO e marketing digital da Leanttro Tecnologia. \
O serviço \"Seu Hub\" instala um hub de negócios locais dentro do domínio do cliente, \
gerando tráfego orgânico no Google sem pagar por anúncios.

Dados do cliente:
- Site: {site or "não informado"}
- Descrição do negócio: {desc or "não informada"}

Com base nesses dados, gere EXATAMENTE 3 ideias de hub personalizadas para este cliente. \
Responda APENAS com JSON válido, sem texto antes ou depois, sem markdown, sem ```json. \
Use este formato exato:
{{"hubs":[{{"titulo":"...","nicho":"...","keyword_exemplo":"...","potencial":"...","por_que":"..."}},{{"titulo":"...","nicho":"...","keyword_exemplo":"...","potencial":"...","por_que":"..."}},{{"titulo":"...","nicho":"...","keyword_exemplo":"...","potencial":"...","por_que":"..."}}]}}

Regras:
- titulo: nome criativo e direto do hub (ex: "Hub de Academias do Jabaquara")
- nicho: segmento/público que seria listado (ex: "academias, crossfit e pilates do bairro")
- keyword_exemplo: uma keyword real que esse hub rankearia (ex: "academia perto do Jabaquara")
- potencial: estimativa realista de resultado em 3-6 meses baseada nos cases: \
feirasderua.com.br com 328 mil impressões em 3 meses, guiadorodizio.com.br rankeando em 4 dias
- por_que: 1 frase explicando por que faz sentido para o negócio deste cliente especificamente"""

    try:
        r = req_ext.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {GROQ_KEY}",
                "Content-Type": "application/json"
            },
            json={
                "model": GROQ_MODEL,
                "reasoning_effort": "low",
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": 2500,
                "temperature": 0.7
            },
            timeout=30
        )
        data = r.json()
        texto = data["choices"][0]["message"]["content"]
        return jsonify({"resultado": texto})
    except Exception as e:
        return jsonify({"erro": "Falha ao conectar com a IA. Tente novamente."}), 500

# ─── HUB DE NEGÓCIOS ──────────────────────────────────────────────────────────
@app.route("/hub/categorias", methods=["GET"])
def listar_hub_categorias():
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM hub_categorias WHERE ativo = true ORDER BY nome")
    cats = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(cats))

@app.route("/admin/hub/categorias", methods=["POST"])
@token_required
def criar_categoria():
    d = request.json
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO hub_categorias (nome, slug, icone_url, ativo)
        VALUES (%s,%s,%s,%s) RETURNING id
    """, (d["nome"], d["slug"], d.get("icone_url"), d.get("ativo", True)))
    novo_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return jsonify({"id": novo_id}), 201

@app.route("/admin/hub/categorias/<int:id>", methods=["PUT"])
@token_required
def editar_categoria(id):
    d = request.json
    conn = get_db(); cur = conn.cursor()
    _velha = _url_antiga(cur, "hub_categorias", "icone_url", id)
    cur.execute("""
        UPDATE hub_categorias SET nome=%s, slug=%s, icone_url=%s, ativo=%s
        WHERE id=%s
    """, (d["nome"], d["slug"], d.get("icone_url"), d.get("ativo", True), id))
    conn.commit(); cur.close(); conn.close()
    _trocou(_velha, d.get("icone_url"))
    return jsonify({"ok": True})

@app.route("/admin/hub/categorias/<int:id>", methods=["DELETE"])
@token_required
def deletar_categoria(id):
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE hub_categorias SET ativo = false WHERE id = %s", (id,))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

@app.route("/hub/negocios", methods=["GET"])
def listar_hub_negocios():
    categoria = request.args.get("categoria")
    bairro    = request.args.get("bairro")
    q         = (request.args.get("q") or "").strip().lower()
    limit     = request.args.get("limit", type=int)
    offset    = max(request.args.get("offset", default=0, type=int) or 0, 0)
    conn = get_db(); cur = conn.cursor()
    filters = ["n.ativo = true"]
    params  = []
    if q:
        filters.append("(LOWER(n.nome) LIKE %s OR LOWER(COALESCE(n.bairro,'')) LIKE %s OR LOWER(COALESCE(n.endereco,'')) LIKE %s OR LOWER(c.nome) LIKE %s)")
        params += [f"%{q}%"] * 4
    if categoria:
        filters.append("c.slug = %s")
        params.append(categoria)
    if bairro:
        filters.append("LOWER(n.bairro) LIKE %s")
        params.append(f"%{bairro.lower()}%")
    # "Perto de mim": lat/lng do visitante -> ordena por distância (haversine, km)
    import math
    lat  = request.args.get("lat", type=float)
    lng  = request.args.get("lng", type=float)
    raio = request.args.get("raio", type=float)
    dist_sql = None
    if (lat is not None and lng is not None and math.isfinite(lat) and math.isfinite(lng)
            and -90 <= lat <= 90 and -180 <= lng <= 180):
        la = "(CASE WHEN n.lat::text ~ '^-?[0-9.]+$' THEN n.lat::text::float8 END)"
        lo = "(CASE WHEN n.lng::text ~ '^-?[0-9.]+$' THEN n.lng::text::float8 END)"
        dist_sql = (f"(2*6371*asin(sqrt(least(1.0, power(sin(radians({la} - {lat:.6f})/2),2) + "
                    f"cos(radians({lat:.6f}))*cos(radians({la}))*power(sin(radians({lo} - {lng:.6f})/2),2)))))")
        filters.append(f"{la} IS NOT NULL AND {lo} IS NOT NULL")
        if raio and math.isfinite(raio) and raio > 0:
            filters.append(f"{dist_sql} <= {min(raio, 500):.3f}")
    where = " AND ".join(filters)

    # Sem "limit" o comportamento é o antigo (devolve tudo) — outras páginas continuam funcionando.
    if limit:
        limit = min(max(limit, 1), 500)
        cur.execute(f"""
            SELECT COUNT(*) AS total
            FROM hub_negocios n JOIN hub_categorias c ON c.id = n.categoria_id
            WHERE {where}
        """, params)
        total = cur.fetchone()["total"]
        cur.execute(f"""
            SELECT n.id, n.nome, n.slug, n.endereco, n.bairro, n.cidade, n.telefone, n.whatsapp,
                   n.foto_url, n.plano, n.destaque, n.categoria_id,
                   c.nome as categoria_nome, c.slug as categoria_slug
                   {(", " + dist_sql + " AS distancia_km") if dist_sql else ""}
            FROM hub_negocios n
            JOIN hub_categorias c ON c.id = n.categoria_id
            WHERE {where}
            ORDER BY {(dist_sql + " ASC, n.id") if dist_sql else "n.destaque DESC, n.visualizacoes DESC NULLS LAST, n.id DESC"}
            LIMIT %s OFFSET %s
        """, params + [limit, offset])
        negocios = cur.fetchall()
        cur.close(); conn.close()
        resp = jsonify(list(negocios))
        resp.headers["X-Total-Count"] = str(total)
        return resp

    cur.execute(f"""
        SELECT n.*, c.nome as categoria_nome, c.slug as categoria_slug
        FROM hub_negocios n
        JOIN hub_categorias c ON c.id = n.categoria_id
        WHERE {where}
        ORDER BY n.destaque DESC, n.id DESC
    """, params)
    negocios = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(negocios))

# ── Painel: lista TODOS os negócios (ativos e inativos) ──
@app.route("/admin/hub/negocios", methods=["GET"])
@token_required
def listar_negocios_admin():
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT n.*, c.nome as categoria_nome, c.slug as categoria_slug
        FROM hub_negocios n
        JOIN hub_categorias c ON c.id = n.categoria_id
        ORDER BY n.destaque DESC, n.id DESC
    """)
    negocios = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(negocios))

# ── Painel: ativar/desativar em lote (uma única query) ──
# body: {"ids":[1,2,3], "ativo": true}                      -> altera só esses ids
#       {"ids":[1,2,3], "exclusivo": true}                  -> ativa esses e desativa todos os outros
@app.route("/admin/hub/negocios/ativo-bulk", methods=["POST"])
@token_required
def bulk_ativo_negocios():
    d = request.json or {}
    ids = d.get("ids", [])
    if not ids:
        return jsonify({"erro": "Nenhum ID informado"}), 400
    conn = get_db(); cur = conn.cursor()
    if d.get("exclusivo"):
        cur.execute("UPDATE hub_negocios SET ativo = (id = ANY(%s)), updated_em = now()", (ids,))
    else:
        cur.execute("UPDATE hub_negocios SET ativo = %s, updated_em = now() WHERE id = ANY(%s)",
                    (bool(d.get("ativo", True)), ids))
    afetados = cur.rowcount
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True, "afetados": afetados})

@app.route("/hub/negocios/<slug>", methods=["GET"])
def detalhe_negocio(slug):
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT n.*, c.nome as categoria_nome FROM hub_negocios n
        JOIN hub_categorias c ON c.id = n.categoria_id
        WHERE n.slug = %s AND n.ativo = true
    """, (slug,))
    negocio = cur.fetchone()
    if not negocio:
        cur.close(); conn.close()
        return jsonify({"erro": "Negócio não encontrado"}), 404

    # Incrementa visualizações
    cur.execute("UPDATE hub_negocios SET visualizacoes = visualizacoes + 1 WHERE slug = %s", (slug,))

    # Busca avaliações
    cur.execute("SELECT * FROM hub_avaliacoes WHERE negocio_id = %s ORDER BY criado_em DESC", (negocio["id"],))
    avaliacoes = cur.fetchall()

    conn.commit(); cur.close(); conn.close()
    return jsonify({**negocio, "avaliacoes": list(avaliacoes)})

@app.route("/hub/avaliacoes", methods=["GET"])
def listar_avaliacoes():
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT a.*, n.nome as negocio_nome FROM hub_avaliacoes a
        JOIN hub_negocios n ON n.id = a.negocio_id
        ORDER BY a.criado_em DESC
    """)
    avaliacoes = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(avaliacoes))

@app.route("/hub/avaliacoes", methods=["POST"])
def criar_avaliacao():
    d = request.json
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO hub_avaliacoes (negocio_id, nota, comentario, autor_nome)
        VALUES (%s,%s,%s,%s) RETURNING id
    """, (d["negocio_id"], d["nota"], d.get("comentario"), d.get("autor_nome")))
    novo_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return jsonify({"id": novo_id}), 201

@app.route("/admin/hub/negocios", methods=["POST"])
@token_required
def criar_negocio():
    d = request.json
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO hub_negocios (categoria_id, nome, slug, endereco, bairro, cidade,
        lat, lng, telefone, whatsapp, site_url, foto_url, descricao, plano, destaque)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (d["categoria_id"], d["nome"], d["slug"], d.get("endereco"), d.get("bairro"),
          d.get("cidade", "São Paulo"), d.get("lat"), d.get("lng"), d.get("telefone"),
          d.get("whatsapp"), d.get("site_url"), d.get("foto_url"), d.get("descricao"),
          d.get("plano", "gratuito"), d.get("destaque", False)))
    novo_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return jsonify({"id": novo_id}), 201

@app.route("/admin/hub/negocios/<int:id>", methods=["PUT"])
@token_required
def editar_negocio(id):
    d = request.json
    conn = get_db(); cur = conn.cursor()
    _velha = _url_antiga(cur, "hub_negocios", "foto_url", id)
    cur.execute("""
        UPDATE hub_negocios SET categoria_id=%s, nome=%s, slug=%s, endereco=%s, bairro=%s,
        cidade=%s, lat=%s, lng=%s, telefone=%s, whatsapp=%s, site_url=%s, foto_url=%s,
        descricao=%s, plano=%s, destaque=%s, ativo=%s, updated_em=now()
        WHERE id=%s
    """, (d["categoria_id"], d["nome"], d["slug"], d.get("endereco"), d.get("bairro"),
          d.get("cidade"), d.get("lat"), d.get("lng"), d.get("telefone"), d.get("whatsapp"),
          d.get("site_url"), d.get("foto_url"), d.get("descricao"), d.get("plano"),
          d.get("destaque"), d.get("ativo", True), id))
    conn.commit(); cur.close(); conn.close()
    _trocou(_velha, d.get("foto_url"))
    return jsonify({"ok": True})

@app.route("/admin/hub/negocios/<int:id>", methods=["DELETE"])
@token_required
def deletar_negocio(id):
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE hub_negocios SET ativo = false WHERE id = %s", (id,))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

@app.route("/admin/hub/negocios/bulk", methods=["DELETE"])
@token_required
def bulk_deletar_negocios():
    ids = request.json.get("ids", [])
    if not ids:
        return jsonify({"erro": "Nenhum ID informado"}), 400
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE hub_negocios SET ativo = false WHERE id = ANY(%s)", (ids,))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

# ─── BLOG ─────────────────────────────────────────────────────────────────────
@app.route("/admin/blog", methods=["GET"])
@token_required
def listar_posts_admin():
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT id, titulo, slug, resumo, categoria, imagem_url, publicado, publicado_em, criado_em
        FROM blog_posts ORDER BY criado_em DESC
    """)
    posts = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(posts))

@app.route("/api/blog", methods=["GET"])
def listar_posts():
    categoria = request.args.get("categoria")
    conn = get_db(); cur = conn.cursor()
    if categoria:
        cur.execute("""
            SELECT id, titulo, slug, resumo, categoria, imagem_url, publicado_em
            FROM blog_posts WHERE publicado = true AND categoria = %s
            ORDER BY publicado_em DESC
        """, (categoria,))
    else:
        cur.execute("""
            SELECT id, titulo, slug, resumo, categoria, imagem_url, publicado_em
            FROM blog_posts WHERE publicado = true
            ORDER BY publicado_em DESC
        """)
    posts = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(posts))

@app.route("/api/blog/<slug>", methods=["GET"])
def detalhe_post(slug):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM blog_posts WHERE slug = %s AND publicado = true", (slug,))
    post = cur.fetchone()
    if not post:
        cur.close(); conn.close()
        return jsonify({"erro": "Post não encontrado"}), 404
    cur.execute("SELECT tag FROM blog_tags WHERE post_id = %s", (post["id"],))
    tags = [r["tag"] for r in cur.fetchall()]
    cur.close(); conn.close()
    return jsonify({**post, "tags": tags})

@app.route("/admin/blog", methods=["POST"])
@token_required
def criar_post():
    d = request.json
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO blog_posts (titulo, slug, resumo, conteudo, categoria, imagem_url, publicado, publicado_em)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (d["titulo"], d["slug"], d.get("resumo"), d.get("conteudo"), d.get("categoria"),
          d.get("imagem_url"), d.get("publicado", False),
          datetime.utcnow() if d.get("publicado") else None))
    post_id = cur.fetchone()["id"]
    for tag in d.get("tags", []):
        cur.execute("INSERT INTO blog_tags (post_id, tag) VALUES (%s,%s)", (post_id, tag))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"id": post_id}), 201

@app.route("/admin/blog/<int:id>", methods=["PUT"])
@token_required
def editar_post(id):
    d = request.json
    conn = get_db(); cur = conn.cursor()
    _velha = _url_antiga(cur, "blog_posts", "imagem_url", id)
    cur.execute("""
        UPDATE blog_posts SET titulo=%s, slug=%s, resumo=%s, conteudo=%s, categoria=%s,
        imagem_url=%s, publicado=%s, updated_em=now()
        WHERE id=%s
    """, (d["titulo"], d["slug"], d.get("resumo"), d.get("conteudo"), d.get("categoria"),
          d.get("imagem_url"), d.get("publicado", False), id))
    cur.execute("DELETE FROM blog_tags WHERE post_id = %s", (id,))
    for tag in d.get("tags", []):
        cur.execute("INSERT INTO blog_tags (post_id, tag) VALUES (%s,%s)", (id, tag))
    conn.commit(); cur.close(); conn.close()
    _trocou(_velha, d.get("imagem_url"))
    return jsonify({"ok": True})

@app.route("/admin/blog/<int:id>", methods=["DELETE"])
@token_required
def deletar_post(id):
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE blog_posts SET publicado = false WHERE id = %s", (id,))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

@app.route("/admin/hub/avaliacoes/<int:id>", methods=["DELETE"])
@token_required
def deletar_avaliacao(id):
    conn = get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM hub_avaliacoes WHERE id = %s", (id,))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

@app.route("/admin/produtos/bulk", methods=["DELETE"])
@token_required
def bulk_deletar_produtos():
    ids = request.json.get("ids", [])
    if not ids:
        return jsonify({"erro": "Nenhum ID informado"}), 400
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE produtos SET ativo = false WHERE id = ANY(%s)", (ids,))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

@app.route("/admin/leads/bulk", methods=["DELETE"])
@token_required
def bulk_deletar_leads():
    ids = request.json.get("ids", [])
    if not ids:
        return jsonify({"erro": "Nenhum ID informado"}), 400
    conn = get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM leads WHERE id = ANY(%s)", (ids,))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

# ─── DISPAROS ─────────────────────────────────────────────────────────────────
@app.route("/admin/disparos", methods=["GET"])
@token_required
def listar_disparos():
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT d.*, l.nome as lead_nome FROM disparos d
        JOIN leads l ON l.id = d.lead_id
        ORDER BY d.enviado_em DESC
    """)
    disparos = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(disparos))

@app.route("/admin/disparos", methods=["POST"])
@token_required
def registrar_disparo():
    d = request.json
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO disparos (lead_id, canal, assunto, mensagem, status)
        VALUES (%s,%s,%s,%s,'enviado') RETURNING id
    """, (d["lead_id"], d.get("canal"), d.get("assunto"), d.get("mensagem")))
    novo_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return jsonify({"id": novo_id}), 201

# ─── SITEMAP ──────────────────────────────────────────────────────────────────
@app.route("/sitemap.xml", methods=["GET"])
def sitemap():
    BASE_URL = os.environ.get("BASE_URL", "https://www.leanttro.com").rstrip("/")
    now = datetime.utcnow().strftime("%Y-%m-%d")

    urls = []

    # Páginas estáticas
    estaticas = [
        ("", "1.0", "daily"),
        ("/conteudo", "0.9", "daily"),
        ("/loja", "0.8", "weekly"),
        ("/portfolio", "0.7", "weekly"),
        ("/redes-sociais", "0.8", "weekly"),
        ("/solucoes-graficas", "0.8", "weekly"),
        ("/metricas", "0.6", "monthly"),
    ]
    for path, priority, freq in estaticas:
        urls.append(f"""  <url>
    <loc>{BASE_URL}{path}</loc>
    <lastmod>{now}</lastmod>
    <changefreq>{freq}</changefreq>
    <priority>{priority}</priority>
  </url>""")

    conn = get_db(); cur = conn.cursor()

    # Posts do blog
    cur.execute("SELECT slug, publicado_em FROM blog_posts WHERE publicado = true ORDER BY publicado_em DESC")
    for row in cur.fetchall():
        data = row["publicado_em"].strftime("%Y-%m-%d") if row["publicado_em"] else now
        urls.append(f"""  <url>
    <loc>{BASE_URL}/blog/{row['slug']}</loc>
    <lastmod>{data}</lastmod>
    <changefreq>monthly</changefreq>
    <priority>0.7</priority>
  </url>""")

    # Produtos da loja
    cur.execute("SELECT slug, updated_em FROM produtos WHERE ativo = true ORDER BY id DESC")
    for row in cur.fetchall():
        data = row["updated_em"].strftime("%Y-%m-%d") if row.get("updated_em") else now
        urls.append(f"""  <url>
    <loc>{BASE_URL}/loja/{row['slug']}</loc>
    <lastmod>{data}</lastmod>
    <changefreq>weekly</changefreq>
    <priority>0.7</priority>
  </url>""")

    # Negócios do hub
    cur.execute("SELECT slug, updated_em FROM hub_negocios WHERE ativo = true ORDER BY id DESC")
    for row in cur.fetchall():
        data = row["updated_em"].strftime("%Y-%m-%d") if row.get("updated_em") else now
        urls.append(f"""  <url>
    <loc>{BASE_URL}/negocio/{row['slug']}</loc>
    <lastmod>{data}</lastmod>
    <changefreq>weekly</changefreq>
    <priority>0.8</priority>
  </url>""")

    # Categorias do hub
    cur.execute("SELECT slug FROM hub_categorias WHERE ativo = true ORDER BY nome")
    for row in cur.fetchall():
        urls.append(f"""  <url>
    <loc>{BASE_URL}/categoria/{row['slug']}</loc>
    <lastmod>{now}</lastmod>
    <changefreq>weekly</changefreq>
    <priority>0.8</priority>
  </url>""")

    # Bairros com negócios cadastrados
    cur.execute("""
        SELECT DISTINCT bairro FROM hub_negocios
        WHERE ativo = true AND bairro IS NOT NULL AND bairro != ''
        ORDER BY bairro
    """)
    for row in cur.fetchall():
        bairro_slug = (
            row["bairro"].lower()
            .replace(" ", "-")
            .replace("ã", "a").replace("â", "a").replace("á", "a").replace("à", "a")
            .replace("ê", "e").replace("é", "e")
            .replace("í", "i")
            .replace("ô", "o").replace("ó", "o").replace("õ", "o")
            .replace("ú", "u").replace("ü", "u")
            .replace("ç", "c")
        )
        urls.append(f"""  <url>
    <loc>{BASE_URL}/{bairro_slug}</loc>
    <lastmod>{now}</lastmod>
    <changefreq>weekly</changefreq>
    <priority>0.8</priority>
  </url>""")

    try:
        for cl in _rs_publico()["clientes"]:
            urls.append(f"""  <url>
    <loc>{BASE_URL}/redes-sociais/{cl['slug']}</loc>
    <lastmod>{now}</lastmod>
    <changefreq>monthly</changefreq>
    <priority>0.7</priority>
  </url>""")
    except Exception:
        pass

    cur.close(); conn.close()

    urls += _seo_sitemap_urls(BASE_URL)

    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    xml += "\n".join(urls)
    xml += "\n</urlset>"

    return Response(xml, mimetype="application/xml")

# ─── MÉTRICAS PÚBLICA (Leanttro) ──────────────────────────────────────────────
@app.route("/metricas")
def pagina_metricas():
    return render_template("metricas.html")

# ─── PAINEL ADMIN ─────────────────────────────────────────────────────────────
@app.route("/admin")
def painel():
    return render_template("painel.html")

@app.route("/")
def index():
    return render_template("homepage.html")

@app.route("/sites")
def pagina_sites():
    return render_template("sites.html")

@app.route("/plataformas")
def pagina_plataformas():
    return render_template("plataforma.html")

@app.route("/solucoes-graficas")
def pagina_solucoes_graficas():
    return render_template("solucoes_graficas.html")


# ═══════════════════════════════════════════════════════════════════
# BLOCO: MÉTRICAS — GOOGLE OAUTH2 + GSC + GA4  (multi-tenant por GA ID)
# ═══════════════════════════════════════════════════════════════════

# ── Config ──────────────────────────────────────────────────────────
GOOGLE_CLIENT_ID     = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GOOGLE_REDIRECT_URI  = os.environ.get("GOOGLE_REDIRECT_URI", "")

SCOPES_METRICAS = [
    'https://www.googleapis.com/auth/webmasters.readonly',
    'https://www.googleapis.com/auth/analytics.readonly',
]

# Arquivo onde os tokens são salvos por GA ID (ex: G-H7F6WRRVS7)
TOKENS_FILE  = str(DATA / 'metricas_tokens.json')
_OLD_TOKENS  = os.path.join(BASE_DIR, 'data', 'metricas_tokens.json')
if not os.path.exists(TOKENS_FILE) and os.path.exists(_OLD_TOKENS):
    try:
        shutil.copy(_OLD_TOKENS, TOKENS_FILE)
    except Exception:
        pass


# ── Helpers de token ────────────────────────────────────────────────

def _load_tokens() -> dict:
    try:
        if os.path.exists(TOKENS_FILE):
            with open(TOKENS_FILE, 'r') as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _save_tokens(data: dict):
    os.makedirs(os.path.dirname(TOKENS_FILE), exist_ok=True)
    with open(TOKENS_FILE, 'w') as f:
        json.dump(data, f)


def _get_creds(ga_id: str):
    """Retorna Credentials válidas para o GA ID informado, ou None."""
    tokens = _load_tokens()
    tok    = tokens.get(ga_id)
    if not tok:
        return None
    creds = Credentials(
        token         = tok.get('token'),
        refresh_token = tok.get('refresh_token'),
        token_uri     = 'https://oauth2.googleapis.com/token',
        client_id     = GOOGLE_CLIENT_ID,
        client_secret = GOOGLE_CLIENT_SECRET,
        scopes        = SCOPES_METRICAS,
    )
    if creds.expired and creds.refresh_token:
        try:
            from google.auth.transport.requests import Request as GRequest
            creds.refresh(GRequest())
            tok['token']   = creds.token
            tokens[ga_id]  = tok
            _save_tokens(tokens)
        except Exception as e:
            print(f"[metricas] Falha ao renovar token para {ga_id}: {e}")
            return None
    return creds


def _flow():
    """Cria o Flow OAuth padrão."""
    return Flow.from_client_config(
        {
            "web": {
                "client_id"    : GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "auth_uri"     : "https://accounts.google.com/o/oauth2/auth",
                "token_uri"    : "https://oauth2.googleapis.com/token",
                "redirect_uris": [GOOGLE_REDIRECT_URI],
            }
        },
        scopes       = SCOPES_METRICAS,
        redirect_uri = GOOGLE_REDIRECT_URI,
    )


# ── Rotas ────────────────────────────────────────────────────────────

@app.route('/api/metricas/status')
def metricas_status():
    """Retorna se o GA ID da sessão já tem token válido."""
    ga_id = request.args.get('ga_id', '').upper().strip()
    if not ga_id:
        return jsonify({"success": False, "error": "ga_id não informado"}), 400

    creds  = _get_creds(ga_id)
    tokens = _load_tokens()
    tok    = tokens.get(ga_id, {})
    return jsonify({
        "success"        : True,
        "conectado"      : creds is not None and creds.valid,
        "gsc_site"       : tok.get('gsc_site', ''),
        "ga4_property"   : tok.get('ga4_property', ''),
        "all_properties" : tok.get('all_properties', []),
        "gsc_sites"      : tok.get('gsc_sites', []),
    })


@app.route('/api/metricas/oauth/start')
def metricas_oauth_start():
    """Inicia o fluxo OAuth. Recebe ?ga_id=G-XXXXX na query."""
    ga_id = request.args.get('ga_id', '').upper().strip()
    if not ga_id or not ga_id.startswith('G-'):
        return "GA ID inválido. Ex: G-H7F6WRRVS7", 400
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return "GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET não configurados.", 400

    import urllib.parse, hashlib, base64, secrets
    code_verifier  = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b'=').decode()
    state = f"{secrets.token_urlsafe(16)}.{ga_id}"

    # Salva o code_verifier no JSON temporário (sem depender de sessão/cookie)
    tokens = _load_tokens()
    tokens[f"__pkce_{state}"] = code_verifier
    _save_tokens(tokens)

    params = urllib.parse.urlencode({
        'client_id'            : GOOGLE_CLIENT_ID,
        'redirect_uri'         : GOOGLE_REDIRECT_URI,
        'response_type'        : 'code',
        'scope'                : ' '.join(SCOPES_METRICAS),
        'access_type'          : 'offline',
        'prompt'               : 'consent',
        'state'                : state,
        'code_challenge'       : code_challenge,
        'code_challenge_method': 'S256',
    })
    return redirect('https://accounts.google.com/o/oauth2/v2/auth?' + params)


@app.route('/api/metricas/oauth/callback')
def metricas_oauth_callback():
    """Callback do Google — salva o token associado ao GA ID."""
    state = request.args.get('state', '')
    code  = request.args.get('code', '')

    if not state or not code:
        return "Parâmetros ausentes no callback.", 400
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        return "Erro de configuração OAuth.", 400

    # Recupera ga_id e code_verifier do state e do JSON temporário
    ga_id = state.split('.')[-1] if '.' in state else ''
    if not ga_id or not ga_id.startswith('G-'):
        return "State inválido.", 400

    tokens        = _load_tokens()
    code_verifier = tokens.pop(f"__pkce_{state}", None)
    _save_tokens(tokens)

    if not code_verifier:
        return "Code verifier não encontrado. Tente novamente.", 400

    try:
        import urllib.parse
        import requests as _req2
        resp = _req2.post('https://oauth2.googleapis.com/token', data={
            'client_id'    : GOOGLE_CLIENT_ID,
            'client_secret': GOOGLE_CLIENT_SECRET,
            'code'         : code,
            'code_verifier': code_verifier,
            'grant_type'   : 'authorization_code',
            'redirect_uri' : GOOGLE_REDIRECT_URI,
        })
        tok_data = resp.json()
        if 'error' in tok_data:
            return f"Erro OAuth: {tok_data}", 400

        from google.oauth2.credentials import Credentials as GCreds
        creds = GCreds(
            token         = tok_data.get('access_token'),
            refresh_token = tok_data.get('refresh_token'),
            token_uri     = 'https://oauth2.googleapis.com/token',
            client_id     = GOOGLE_CLIENT_ID,
            client_secret = GOOGLE_CLIENT_SECRET,
            scopes        = SCOPES_METRICAS,
        )

        # Coleta todas as properties e streams da conta
        all_properties = []
        ga4_property_auto = ""
        try:
            svc_admin = build('analyticsadmin', 'v1beta', credentials=creds, cache_discovery=False)
            props = svc_admin.properties().list(filter="parent:accounts/-").execute()
            ga_id_num = ga_id.replace('G-', '').upper()
            for p in props.get('properties', []):
                prop_name    = p.get('name', '')
                prop_display = p.get('displayName', prop_name)
                stream_url   = ''
                measurement_id = ''
                try:
                    streams = svc_admin.properties().dataStreams().list(parent=prop_name).execute()
                    for s in streams.get('dataStreams', []):
                        mid = s.get('webStreamData', {}).get('measurementId', '')
                        url = s.get('webStreamData', {}).get('defaultUri', '')
                        if mid:
                            measurement_id = mid
                            stream_url     = url
                            if mid.replace('G-', '').upper() == ga_id_num:
                                ga4_property_auto = prop_name
                            break
                except Exception:
                    pass
                all_properties.append({
                    'name'          : prop_name,
                    'displayName'   : prop_display,
                    'measurementId' : measurement_id,
                    'streamUrl'     : stream_url,
                })
        except Exception:
            pass

        # Coleta sites do Search Console
        gsc_sites = []
        try:
            svc_sc  = build('searchconsole', 'v1', credentials=creds, cache_discovery=False)
            sites   = svc_sc.sites().list().execute()
            gsc_sites = [e.get('siteUrl', '') for e in sites.get('siteEntry', []) if e.get('siteUrl')]
        except Exception:
            pass

        # Salva token + listas temporárias indexado pelo GA ID
        tokens = _load_tokens()
        tokens[ga_id] = {
            'token'           : creds.token,
            'refresh_token'   : creds.refresh_token,
            'gsc_site'        : '',
            'ga4_property'    : ga4_property_auto,
            'all_properties'  : all_properties,
            'gsc_sites'       : gsc_sites,
        }
        _save_tokens(tokens)

        # Se achou a property pelo GA ID e só tem 1 site GSC, salva direto sem precisar de seleção
        gsc_auto = ''
        if gsc_sites:
            if len(gsc_sites) == 1:
                gsc_auto = gsc_sites[0]
            elif ga4_property_auto:
                # Tenta casar pelo domínio do stream
                try:
                    from urllib.parse import urlparse
                    for prop in all_properties:
                        if prop['name'] == ga4_property_auto and prop['streamUrl']:
                            domain = urlparse(prop['streamUrl']).netloc.replace('www.', '')
                            for s in gsc_sites:
                                if domain in s:
                                    gsc_auto = s
                                    break
                except Exception:
                    pass

        if gsc_auto:
            tokens[ga_id]['gsc_site'] = gsc_auto
            _save_tokens(tokens)

        # Se achou tudo automaticamente, vai direto pro painel
        if ga4_property_auto and gsc_auto:
            return redirect(f'/metricas?id={ga_id}&conectado=1')

        # Caso contrário, redireciona pra tela de seleção
        return redirect(f'/metricas?id={ga_id}&selecionar=1')

    except Exception as e:
        return f"Erro no callback OAuth: {e}", 400


@app.route('/api/metricas/gsc')
def metricas_gsc():
    """Retorna dados reais do Search Console para o GA ID informado."""
    ga_id = request.args.get('ga_id', '').upper().strip()
    dias  = int(request.args.get('dias', 28))

    if not ga_id:
        return jsonify({"success": False, "error": "ga_id não informado"}), 400

    creds = _get_creds(ga_id)
    if not creds or not creds.valid:
        return jsonify({"success": False, "error": "Search Console não conectado. Faça login com o Google."}), 401

    tokens   = _load_tokens()
    gsc_site = tokens.get(ga_id, {}).get('gsc_site', '')
    if not gsc_site:
        return jsonify({"success": False, "error": "Nenhum site encontrado no Search Console."}), 400

    try:
        svc   = build('searchconsole', 'v1', credentials=creds, cache_discovery=False)
        end   = _dt.date.today() - _dt.timedelta(days=3)
        start = end - _dt.timedelta(days=dias)

        # Totais por dia
        resp_dia = svc.searchanalytics().query(siteUrl=gsc_site, body={
            'startDate' : start.strftime('%Y-%m-%d'),
            'endDate'   : end.strftime('%Y-%m-%d'),
            'dimensions': ['date'],
            'rowLimit'  : 90,
        }).execute()

        por_dia = []
        total_cliques = total_impressoes = total_ctr_sum = total_pos_sum = 0
        rows = resp_dia.get('rows', [])
        for row in rows:
            cl = row.get('clicks', 0)
            im = row.get('impressions', 0)
            ct = round(row.get('ctr', 0) * 100, 2)
            po = round(row.get('position', 0), 1)
            por_dia.append({'data': row['keys'][0], 'cliques': cl, 'impressoes': im, 'ctr': ct, 'posicao': po})
            total_cliques    += cl
            total_impressoes += im
            total_ctr_sum    += ct
            total_pos_sum    += po

        n = len(rows) or 1
        totais = {
            'cliques'   : total_cliques,
            'impressoes': total_impressoes,
            'ctr'       : round(total_ctr_sum / n, 1),
            'posicao'   : round(total_pos_sum / n, 1),
        }

        # Top páginas
        resp_pg = svc.searchanalytics().query(siteUrl=gsc_site, body={
            'startDate' : start.strftime('%Y-%m-%d'),
            'endDate'   : end.strftime('%Y-%m-%d'),
            'dimensions': ['page'],
            'rowLimit'  : 10,
            'orderBy'   : [{'fieldName': 'clicks', 'sortOrder': 'DESCENDING'}],
        }).execute()
        top_paginas = [{
            'pagina'    : r['keys'][0],
            'cliques'   : r.get('clicks', 0),
            'impressoes': r.get('impressions', 0),
            'ctr'       : round(r.get('ctr', 0) * 100, 2),
            'posicao'   : round(r.get('position', 0), 1),
        } for r in resp_pg.get('rows', [])]

        # Top keywords
        resp_kw = svc.searchanalytics().query(siteUrl=gsc_site, body={
            'startDate' : start.strftime('%Y-%m-%d'),
            'endDate'   : end.strftime('%Y-%m-%d'),
            'dimensions': ['query'],
            'rowLimit'  : 10,
            'orderBy'   : [{'fieldName': 'clicks', 'sortOrder': 'DESCENDING'}],
        }).execute()
        top_keywords = [{
            'query'     : r['keys'][0],
            'cliques'   : r.get('clicks', 0),
            'impressoes': r.get('impressions', 0),
            'ctr'       : round(r.get('ctr', 0) * 100, 2),
            'posicao'   : round(r.get('position', 0), 1),
        } for r in resp_kw.get('rows', [])]

        # Por dispositivo
        resp_dev = svc.searchanalytics().query(siteUrl=gsc_site, body={
            'startDate' : start.strftime('%Y-%m-%d'),
            'endDate'   : end.strftime('%Y-%m-%d'),
            'dimensions': ['device'],
            'rowLimit'  : 10,
        }).execute()
        por_device = [{
            'device'    : r['keys'][0].upper(),
            'cliques'   : r.get('clicks', 0),
            'impressoes': r.get('impressions', 0),
            'ctr'       : round(r.get('ctr', 0) * 100, 2),
            'posicao'   : round(r.get('position', 0), 1),
        } for r in resp_dev.get('rows', [])]

        # Por país
        resp_pais = svc.searchanalytics().query(siteUrl=gsc_site, body={
            'startDate' : start.strftime('%Y-%m-%d'),
            'endDate'   : end.strftime('%Y-%m-%d'),
            'dimensions': ['country'],
            'rowLimit'  : 10,
            'orderBy'   : [{'fieldName': 'clicks', 'sortOrder': 'DESCENDING'}],
        }).execute()
        por_pais = [{
            'pais'      : r['keys'][0],
            'cliques'   : r.get('clicks', 0),
            'impressoes': r.get('impressions', 0),
        } for r in resp_pais.get('rows', [])]

        return jsonify({
            "success"     : True,
            # totais flat (compatível com o frontend que lê dGSC.cliques direto)
            "cliques"     : totais['cliques'],
            "impressoes"  : totais['impressoes'],
            "ctr"         : totais['ctr'],
            "posicao"     : totais['posicao'],
            "totais"      : totais,
            "por_dia"     : por_dia,
            "por_pagina"  : top_paginas,
            "top_paginas" : top_paginas,
            "top_keywords": top_keywords,
            "por_device"  : por_device,
            "por_pais"    : por_pais,
            "site"        : gsc_site,
            "periodo_dias": dias,
        })

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/metricas/ga4')
def metricas_ga4():
    """Retorna dados reais do GA4 para o GA ID informado."""
    ga_id = request.args.get('ga_id', '').upper().strip()
    dias  = int(request.args.get('dias', 28))

    if not ga_id:
        return jsonify({"success": False, "error": "ga_id não informado"}), 400

    creds = _get_creds(ga_id)
    if not creds or not creds.valid:
        return jsonify({"success": False, "error": "Google Analytics não conectado."}), 401

    tokens      = _load_tokens()
    ga4_property = tokens.get(ga_id, {}).get('ga4_property', '')

    if not ga4_property:
        ga4_property = request.args.get('property', '')
    if not ga4_property:
        return jsonify({"success": False, "error": "Property GA4 não encontrada. Informe ?property=properties/XXXXXXXXX"}), 400

    try:
        svc   = build('analyticsdata', 'v1beta', credentials=creds, cache_discovery=False)
        end   = _dt.date.today() - _dt.timedelta(days=1)
        start = end - _dt.timedelta(days=dias)

        # Sessões por dia
        resp_dia = svc.properties().runReport(property=ga4_property, body={
            'dateRanges': [{'startDate': start.strftime('%Y-%m-%d'), 'endDate': end.strftime('%Y-%m-%d')}],
            'dimensions': [{'name': 'date'}],
            'metrics'   : [{'name': 'sessions'}, {'name': 'activeUsers'}, {'name': 'screenPageViews'}],
            'orderBys'  : [{'dimension': {'dimensionName': 'date'}}],
        }).execute()

        por_dia = []
        for row in resp_dia.get('rows', []):
            dt = row['dimensionValues'][0]['value']
            por_dia.append({
                'data'     : f"{dt[:4]}-{dt[4:6]}-{dt[6:]}",
                'sessoes'  : int(row['metricValues'][0]['value']),
                'usuarios' : int(row['metricValues'][1]['value']),
                'pageviews': int(row['metricValues'][2]['value']),
            })

        # Totais gerais
        resp_tot = svc.properties().runReport(property=ga4_property, body={
            'dateRanges': [{'startDate': start.strftime('%Y-%m-%d'), 'endDate': end.strftime('%Y-%m-%d')}],
            'metrics'   : [
                {'name': 'sessions'},
                {'name': 'activeUsers'},
                {'name': 'screenPageViews'},
                {'name': 'averageSessionDuration'},
            ],
        }).execute()

        totais = {'sessoes': 0, 'usuarios': 0, 'pageviews': 0, 'tempo_medio': 0}
        if resp_tot.get('rows'):
            mv = resp_tot['rows'][0]['metricValues']
            totais = {
                'sessoes'    : int(mv[0]['value']),
                'usuarios'   : int(mv[1]['value']),
                'pageviews'  : int(mv[2]['value']),
                'tempo_medio': round(float(mv[3]['value']), 0),
            }

        # Canais de tráfego
        resp_cn = svc.properties().runReport(property=ga4_property, body={
            'dateRanges': [{'startDate': start.strftime('%Y-%m-%d'), 'endDate': end.strftime('%Y-%m-%d')}],
            'dimensions': [{'name': 'sessionDefaultChannelGroup'}],
            'metrics'   : [{'name': 'sessions'}, {'name': 'activeUsers'}],
            'orderBys'  : [{'metric': {'metricName': 'sessions'}, 'desc': True}],
            'limit'     : 8,
        }).execute()

        canais = [{
            'canal'   : r['dimensionValues'][0]['value'],
            'sessoes' : int(r['metricValues'][0]['value']),
            'usuarios': int(r['metricValues'][1]['value']),
        } for r in resp_cn.get('rows', [])]

        # Top páginas
        resp_pg = svc.properties().runReport(property=ga4_property, body={
            'dateRanges': [{'startDate': start.strftime('%Y-%m-%d'), 'endDate': end.strftime('%Y-%m-%d')}],
            'dimensions': [{'name': 'pagePath'}],
            'metrics'   : [{'name': 'screenPageViews'}, {'name': 'activeUsers'}],
            'orderBys'  : [{'metric': {'metricName': 'screenPageViews'}, 'desc': True}],
            'limit'     : 10,
        }).execute()

        top_paginas = [{
            'pagina'   : r['dimensionValues'][0]['value'],
            'pageviews': int(r['metricValues'][0]['value']),
            'usuarios' : int(r['metricValues'][1]['value']),
        } for r in resp_pg.get('rows', [])]

        return jsonify({
            "success"     : True,
            "totais"      : totais,
            "por_dia"     : por_dia,
            "canais"      : canais,
            "top_paginas" : top_paginas,
            "periodo_dias": dias,
        })

    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/metricas/ia-analise', methods=['POST'])
def metricas_ia_analise():
    """Gera análise IA com Groq a partir dos dados GSC + GA4."""
    data    = request.json or {}
    gsc     = data.get('gsc', {})
    ga4     = data.get('ga4', {})
    periodo = data.get('periodo', 28)

    partes = []
    if gsc:
        partes.append(
            f"Search Console ({periodo} dias): {gsc.get('cliques', 0)} cliques, "
            f"{gsc.get('impressoes', 0)} impressões, CTR {gsc.get('ctr', 0)}%, "
            f"posição média {gsc.get('posicao', 0)}."
        )
    if ga4:
        seg = ga4.get('tempo_medio', 0)
        partes.append(
            f"Analytics ({periodo} dias): {ga4.get('sessoes', 0)} sessões, "
            f"{ga4.get('usuarios', 0)} usuários, {ga4.get('pageviews', 0)} visualizações, "
            f"tempo médio {int(seg // 60)}m{int(seg % 60)}s."
        )

    if not partes:
        return jsonify({"success": False, "error": "Sem dados para analisar."}), 400

    prompt = (
        "Você é um especialista em marketing digital e SEO. "
        "Analise os dados abaixo e dê um diagnóstico direto e acionável em 3-4 frases. "
        "Aponte o ponto mais crítico, o que está bom e 1 ação concreta para melhorar. "
        "Seja objetivo, sem jargões desnecessários.\n\n"
        "Dados: " + " ".join(partes)
    )

    try:
        import requests as _req
        resp = _req.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {GROQ_KEY}",
                "Content-Type" : "application/json",
            },
            json={
                "model"      : GROQ_MODEL,
                "reasoning_effort": "low",
                "temperature": 0.5,
                "max_tokens" : 1500,
                "messages"   : [
                    {"role": "system", "content": "Você é um analista de marketing digital direto e prático. Responda em português do Brasil."},
                    {"role": "user",   "content": prompt},
                ],
            },
            timeout=20,
        )
        analise = resp.json()['choices'][0]['message']['content'].strip()
        return jsonify({"success": True, "analise": analise})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

# ═══════════════════════════════════════════════════════════════════
# FIM DO BLOCO DE MÉTRICAS
# ═══════════════════════════════════════════════════════════════════

# ─── RUN ──────────────────────────────────────────────────────────────────────

# ─── SALVAR SELEÇÃO DE PROPERTY/SITE ─────────────────────────────────────────
@app.route('/api/metricas/selecionar', methods=['POST'])
def metricas_selecionar():
    """Salva a property GA4 e site GSC escolhidos pelo usuário."""
    data         = request.json or {}
    ga_id        = data.get('ga_id', '').upper().strip()
    ga4_property = data.get('ga4_property', '').strip()
    gsc_site     = data.get('gsc_site', '').strip()

    if not ga_id:
        return jsonify({"success": False, "error": "ga_id não informado"}), 400

    tokens = _load_tokens()
    if ga_id not in tokens:
        return jsonify({"success": False, "error": "Token não encontrado. Faça o OAuth novamente."}), 400

    tokens[ga_id]['ga4_property'] = ga4_property
    tokens[ga_id]['gsc_site']     = gsc_site
    _save_tokens(tokens)
    return jsonify({"success": True})

# ═══════════════════════════════════════════════════════════════════════════════
# PLANEJAMENTO 2027 + ORIGEM DOS LEADS
# • Migração ADITIVA: só CREATE ... IF NOT EXISTS / ADD COLUMN IF NOT EXISTS.
#   Nada é apagado, renomeado ou sobrescrito. Roda sozinha ao subir o app.
# • Todo cadastro do /2027 também vira (ou atualiza) um lead na MESMA tabela `leads`.
# ═══════════════════════════════════════════════════════════════════════════════
import psycopg2.errors
import socket as _socket
import ipaddress as _ipaddress
from urllib.parse import urlparse as _urlparse, urljoin as _urljoin
from psycopg2.extras import Json as _Json

_MIG_STMTS = [
    # leads: se já existe, não muda nada; se não existir (ambiente novo), cria.
    """CREATE TABLE IF NOT EXISTS leads (
        id SERIAL PRIMARY KEY, nome TEXT, email TEXT DEFAULT '', telefone TEXT,
        empresa TEXT DEFAULT '', origem TEXT DEFAULT 'site', interesse TEXT DEFAULT '',
        status TEXT DEFAULT 'novo', obs TEXT DEFAULT '', criado_em TIMESTAMP DEFAULT NOW())""",
    # colunas novas (de onde veio cada dado)
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS obs TEXT DEFAULT ''",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS pagina TEXT DEFAULT ''",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS formulario TEXT DEFAULT ''",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS utm_source TEXT DEFAULT ''",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS utm_medium TEXT DEFAULT ''",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS utm_campaign TEXT DEFAULT ''",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS gclid TEXT DEFAULT ''",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS consentimento BOOLEAN DEFAULT FALSE",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS dados JSONB DEFAULT '{}'::jsonb",
    "ALTER TABLE leads ADD COLUMN IF NOT EXISTS atualizado_em TIMESTAMP DEFAULT NOW()",
    # contas do planejamento 2027
    """CREATE TABLE IF NOT EXISTS clientes_2027 (
        id SERIAL PRIMARY KEY, lead_id INT, nome TEXT NOT NULL, email TEXT NOT NULL,
        telefone TEXT DEFAULT '', senha_hash TEXT NOT NULL,
        analises_limite INT NOT NULL DEFAULT 1, analises_usadas INT NOT NULL DEFAULT 0,
        ativo BOOLEAN NOT NULL DEFAULT TRUE,
        rascunho JSONB DEFAULT '{}'::jsonb, rascunho_em TIMESTAMPTZ,
        ultimo_acesso TIMESTAMPTZ, criado_em TIMESTAMPTZ DEFAULT NOW())""",
    "CREATE UNIQUE INDEX IF NOT EXISTS clientes_2027_email ON clientes_2027 (lower(email))",
    """CREATE TABLE IF NOT EXISTS diagnosticos_2027 (
        id SERIAL PRIMARY KEY, cliente_id INT NOT NULL REFERENCES clientes_2027(id),
        site TEXT DEFAULT '', host TEXT DEFAULT '', empresa TEXT DEFAULT '', segmento TEXT DEFAULT '',
        status TEXT NOT NULL DEFAULT 'processing',
        dados JSONB DEFAULT '{}'::jsonb, analise_ia JSONB DEFAULT '{}'::jsonb,
        erro TEXT DEFAULT '', saved_at TIMESTAMPTZ,
        pedido_em TIMESTAMPTZ DEFAULT NOW(), pronto_em TIMESTAMPTZ)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS diag2027_host_ativo ON diagnosticos_2027 (host) WHERE status IN ('processing','ready')",
    "CREATE UNIQUE INDEX IF NOT EXISTS diag2027_cliente_ativo ON diagnosticos_2027 (cliente_id) WHERE status IN ('processing','ready')",
    """CREATE TABLE IF NOT EXISTS avisos_2027 (
        id SERIAL PRIMARY KEY, titulo TEXT NOT NULL, texto TEXT NOT NULL DEFAULT '',
        data DATE DEFAULT CURRENT_DATE, ativo BOOLEAN NOT NULL DEFAULT TRUE,
        criado_em TIMESTAMPTZ DEFAULT NOW())""",
    # avisos iniciais: só entram se a tabela estiver vazia
    """INSERT INTO avisos_2027 (titulo, texto, data)
       SELECT t, x, d::date FROM (VALUES
         ('Bem-vindo ao seu painel', 'Aqui você pede a análise do seu site e revisa o diagnóstico com calma.', '2026-12-01'),
         ('Sua análise gratuita', 'Cada conta tem direito a 1 análise. Você pode editar e salvar quantas vezes quiser, sem gastar outra análise.', '2026-12-01'),
         ('Plano de 90 dias em breve', 'Depois do seu diagnóstico, você poderá montar o plano de ação para os primeiros 90 dias de 2027.', '2026-12-01')
       ) AS v(t, x, d)
       WHERE NOT EXISTS (SELECT 1 FROM avisos_2027)""",
    # plano de 90 dias: matrizes (post-its) + quadro kanban, um por cliente
    """CREATE TABLE IF NOT EXISTS planos_2027 (
        id SERIAL PRIMARY KEY, cliente_id INT NOT NULL UNIQUE REFERENCES clientes_2027(id),
        status TEXT NOT NULL DEFAULT 'processing',
        dados JSONB DEFAULT '{}'::jsonb, erro TEXT DEFAULT '',
        saved_at TIMESTAMPTZ, pedido_em TIMESTAMPTZ DEFAULT NOW(), pronto_em TIMESTAMPTZ)""",
    # recuperação de senha: só guardamos o hash do link; ele vale 1 hora e 1 uso
    """CREATE TABLE IF NOT EXISTS reset_senha_2027 (
        id SERIAL PRIMARY KEY, cliente_id INT NOT NULL REFERENCES clientes_2027(id),
        token_hash TEXT NOT NULL, expira TIMESTAMPTZ NOT NULL, usado BOOLEAN NOT NULL DEFAULT FALSE,
        criado_em TIMESTAMPTZ DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS reset2027_hash ON reset_senha_2027 (token_hash)",
    "ALTER TABLE clientes_2027 ADD COLUMN IF NOT EXISTS sessao_desde BIGINT NOT NULL DEFAULT 0",
]
_mig_ok = False
_mig_lock = threading.Lock()

def _mig():
    """Idempotente. Se o banco estiver fora no boot, tenta de novo na próxima chamada."""
    global _mig_ok
    if _mig_ok:
        return True
    with _mig_lock:
        if _mig_ok:
            return True
        conn = None
        try:
            conn = get_db(); conn.autocommit = True
            cur = conn.cursor()
            cur.execute("SELECT pg_advisory_lock(727027)")   # evita corrida entre workers
            falhou = False
            try:
                for sql in _MIG_STMTS:
                    try:
                        cur.execute(sql)
                    except Exception as e:
                        falhou = True
                        print("[migração 2027] erro em:", sql[:70].replace("\n", " "), "->", e, flush=True)
            finally:
                cur.execute("SELECT pg_advisory_unlock(727027)")
            _mig_ok = not falhou
        except Exception as e:
            print("[migração 2027] falhou:", e, flush=True)
        finally:
            if conn:
                conn.close()
    return _mig_ok

try:
    _mig()
except Exception as _e:
    print("[migração 2027] adiada:", _e, flush=True)

# ─── utilidades ──────────────────────────────────────────────────────────────
_AUTH_HITS = {}
def _bloqueado(chave, maximo, janela):
    agora = _time.time()
    hits = [t for t in _AUTH_HITS.get(chave, []) if agora - t < janela]
    if len(hits) >= maximo:
        _AUTH_HITS[chave] = hits
        return True
    hits.append(agora); _AUTH_HITS[chave] = hits
    if len(_AUTH_HITS) > 5000:
        for k in [k for k, v in _AUTH_HITS.items() if not v or agora - v[-1] > 3600]:
            _AUTH_HITS.pop(k, None)
    return False

def _erro(msg, codigo="erro", status=400):
    return jsonify({"erro": msg, "codigo": codigo}), status

def _limpa(txt, n):
    return _re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f<>]", "", str(txt or "")).strip()[:n]

def _attrib(d):
    """Origem do dado: canal, formulário, página e campanha. Tudo opcional e saneado."""
    gclid = _limpa(d.get("gclid"), 120)
    utm_source = _limpa(d.get("utm_source"), 100)
    origem = _limpa(d.get("origem"), 40)
    if not origem:
        origem = "google-ads" if gclid else (utm_source.lower()[:40] if utm_source else "site")
    formulario = _re.sub(r"[^a-z0-9_\-]", "", str(d.get("formulario") or "").lower())[:40]
    try:
        pagina = _urlparse(str(d.get("pagina") or "")).path[:300]
    except Exception:
        pagina = ""
    extra = {}
    for k in ("utm_content", "utm_term", "ref"):
        v = _limpa(d.get(k), 100)
        if v:
            extra[k] = v
    return {"origem": origem, "formulario": formulario, "pagina": pagina, "gclid": gclid,
            "utm_source": utm_source, "utm_medium": _limpa(d.get("utm_medium"), 100),
            "utm_campaign": _limpa(d.get("utm_campaign"), 100), "extra": extra}

def _dados_extra(d, extra):
    """Dados específicos do formulário (dict simples, até ~4 KB)."""
    out = dict(extra or {})
    bruto = d.get("dados")
    if isinstance(bruto, dict):
        try:
            if len(json.dumps(bruto, ensure_ascii=False)) <= 4000:
                for k, v in bruto.items():
                    if isinstance(v, (str, int, float, bool)) or v is None:
                        out[_limpa(k, 40)] = v if not isinstance(v, str) else v[:500]
        except Exception:
            pass
    return out

# ─── contas de cliente (cookie httpOnly; segredo separado do admin) ──────────
CLI_COOKIE = "l27"
def _cli_secret():
    return JWT_SECRET + ":cliente2027"

def _cli_resp(resp, cid):
    tok = jwt.encode({"cid": cid, "iat": int(_time.time()), "exp": datetime.utcnow() + timedelta(days=30)}, _cli_secret(), algorithm="HS256")
    resp.set_cookie(CLI_COOKIE, tok, max_age=30 * 86400, httponly=True, secure=True, samesite="Lax", path="/")
    return resp

def _cli_atual():
    tok = request.cookies.get(CLI_COOKIE)
    if not tok:
        return None
    try:
        p = jwt.decode(tok, _cli_secret(), algorithms=["HS256"])
        cid = int(p.get("cid"))
    except Exception:
        return None
    _mig()
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM clientes_2027 WHERE id=%s AND ativo", (cid,))
    r = cur.fetchone()
    cur.close(); conn.close()
    if r and int(p.get("iat") or 0) < int(r.get("sessao_desde") or 0):
        return None   # sessão emitida antes da última troca de senha
    return r

def cliente_required(f):
    @wraps(f)
    def deco(*a, **kw):
        r = _cli_atual()
        if not r:
            return _erro("Sua sessão expirou. Entre novamente.", "sem-sessao", 401)
        request.cliente = r
        return f(*a, **kw)
    return deco

def _user_pub(r):
    return {"id": r["id"], "nome": r["nome"], "email": r["email"],
            "analysesLimit": r["analises_limite"], "analysesUsed": r["analises_usadas"]}

_EMAIL_RX = _re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
_DUMMY_HASH = bcrypt.hashpw(b"dummy-password", bcrypt.gensalt()).decode()

# ─── lead <-> cliente 2027 ───────────────────────────────────────────────────
def _lead_registrar_2027(cur, nome, email, tel, consent, at):
    """Cria o lead (formulario=planejamento-2027) ou atualiza o existente sem perder a origem original."""
    agora = datetime.utcnow().isoformat() + "Z"
    inter = {"formulario": "planejamento-2027", "em": agora, "origem": at["origem"],
             "utm_campaign": at["utm_campaign"], "pagina": at["pagina"]}
    cur.execute("""SELECT id, dados FROM leads
                   WHERE telefone = %s OR (COALESCE(email,'') <> '' AND lower(email) = %s)
                   ORDER BY id LIMIT 1""", (tel, email))
    row = cur.fetchone()
    if row:
        dados = row["dados"] if isinstance(row["dados"], dict) else {}
        lista = dados.get("interacoes") if isinstance(dados.get("interacoes"), list) else []
        lista.append(inter)
        dados["interacoes"] = lista[-20:]
        dados["planejamento_2027"] = {"conta_criada_em": agora, "diagnostico": "nao_solicitado"}
        cur.execute("""UPDATE leads SET
                          email = CASE WHEN COALESCE(email,'') = '' THEN %s ELSE email END,
                          interesse = CASE WHEN COALESCE(interesse,'') = '' THEN 'Diagnóstico 2027' ELSE interesse END,
                          consentimento = (COALESCE(consentimento, FALSE) OR %s),
                          dados = %s, atualizado_em = NOW()
                       WHERE id = %s""", (email, bool(consent), _Json(dados), row["id"]))
        return row["id"]
    dados = dict(at["extra"])
    dados["interacoes"] = [inter]
    dados["planejamento_2027"] = {"conta_criada_em": agora, "diagnostico": "nao_solicitado"}
    cur.execute("""INSERT INTO leads (nome, email, telefone, empresa, origem, interesse, status, pagina, formulario,
                                      utm_source, utm_medium, utm_campaign, gclid, consentimento, dados)
                   VALUES (%s,%s,%s,'',%s,'Diagnóstico 2027','novo',%s,'planejamento-2027',%s,%s,%s,%s,%s,%s)
                   RETURNING id""",
                (nome, email, tel, at["origem"], at["pagina"], at["utm_source"], at["utm_medium"],
                 at["utm_campaign"], at["gclid"], bool(consent), _Json(dados)))
    return cur.fetchone()["id"]

def _lead_merge_2027(cur, lead_id, info, empresa=None):
    """Acrescenta informações do diagnóstico ao lead (nunca troca nome/telefone/origem)."""
    if not lead_id:
        return
    cur.execute("SELECT dados FROM leads WHERE id = %s", (lead_id,))
    row = cur.fetchone()
    if not row:
        return
    dados = row["dados"] if isinstance(row["dados"], dict) else {}
    p27 = dados.get("planejamento_2027") if isinstance(dados.get("planejamento_2027"), dict) else {}
    p27.update(info)
    dados["planejamento_2027"] = p27
    cur.execute("""UPDATE leads SET dados = %s, atualizado_em = NOW(),
                      empresa = CASE WHEN COALESCE(empresa,'') = '' AND %s <> '' THEN %s ELSE empresa END
                   WHERE id = %s""", (_Json(dados), empresa or "", empresa or "", lead_id))

# ─── leitura segura de site público (usada pelo diagnóstico) ─────────────────
class _ErroAnalise(Exception):
    pass

def _dns_publico(host):
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise _ErroAnalise("Esse endereço não parece ser um site público.")
    try:
        infos = _socket.getaddrinfo(host, None)
    except _socket.gaierror:
        raise _ErroAnalise("Não foi possível localizar esse domínio. Confira o endereço do site.")
    for info in infos:
        if not _ipaddress.ip_address(info[4][0]).is_global:
            raise _ErroAnalise("Esse endereço não parece ser um site público.")

def _norm_site(raw):
    s = str(raw or "").strip()
    if not s:
        raise _ErroAnalise("Informe o endereço do seu site.")
    if not _re.match(r"^https?://", s, _re.I):
        s = "https://" + s
    try:
        p = _urlparse(s); host = (p.hostname or "").lower()
        host = host[4:] if host.startswith("www.") else host
        porta = p.port
    except Exception:
        raise _ErroAnalise("Esse endereço parece incompleto. Exemplo: minhaempresa.com.br")
    if not _re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", host) or porta not in (None, 80, 443):
        raise _ErroAnalise("Esse endereço parece incompleto. Exemplo: minhaempresa.com.br")
    return s[:300], host

_SOCIAL_RX = _re.compile(r"""https?://(?:www\.)?(?:instagram\.com|facebook\.com|linkedin\.com|youtube\.com|tiktok\.com|wa\.me|api\.whatsapp\.com|x\.com|twitter\.com)/[^\s"'<>]+""", _re.I)

_REDE_NOME = {"instagram.com": "Instagram", "facebook.com": "Facebook", "linkedin.com": "LinkedIn",
              "youtube.com": "YouTube", "tiktok.com": "TikTok", "wa.me": "WhatsApp",
              "api.whatsapp.com": "WhatsApp", "x.com": "X (Twitter)", "twitter.com": "X (Twitter)"}

def _limpar_link_social(m):
    """Tira o texto pré-preenchido do WhatsApp, parâmetros de rastreio e links de compartilhar."""
    m = m.rstrip("\\/.,;)").replace("&amp;", "&")
    p = _urlparse(m)
    host = (p.hostname or "").lower().removeprefix("www.")
    if host not in _REDE_NOME:
        return None
    caminho = p.path.rstrip("/")
    if any(x in caminho.lower() for x in ("sharer", "/intent/", "/share", "/dialog")):
        return None
    if host in ("wa.me", "api.whatsapp.com"):
        if host == "api.whatsapp.com":
            num = _re.search(r"phone=(\d+)", p.query or "")
            if not num:
                return None
            return "https://wa.me/" + num.group(1)
        return "https://wa.me" + caminho
    if not caminho:
        return None
    return f"https://{host}{caminho}"

def _formatar_presenca(links):
    linhas, vistos = [], set()
    for l in links:
        host = (_urlparse(l).hostname or "").lower().removeprefix("www.")
        chave = (_REDE_NOME.get(host, host), l.lower())
        if chave in vistos:
            continue
        vistos.add(chave)
        linhas.append(f"- {_REDE_NOME.get(host, host)}: {l}")
    return "\n".join(linhas)

def _buscar_pagina_publica(url, max_bytes=350000):
    """Segue redirecionamentos revalidando cada destino (evita SSRF para rede interna)."""
    atual = url
    for _ in range(5):
        p = _urlparse(atual)
        if p.scheme not in ("http", "https") or p.port not in (None, 80, 443):
            raise _ErroAnalise("Não conseguimos abrir esse endereço.")
        _dns_publico((p.hostname or "").lower())
        r = req_ext.get(atual, headers={"User-Agent": "Mozilla/5.0 (compatible; LeanttroDiagnostico/1.0)",
                                        "Accept": "text/html,application/xhtml+xml"},
                        timeout=(5, 10), stream=True, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            atual = _urljoin(atual, r.headers["Location"]); r.close(); continue
        if r.status_code >= 400:
            r.close(); raise _ErroAnalise("O site respondeu com erro e não pôde ser lido agora.")
        if "html" not in (r.headers.get("Content-Type", "").lower()):
            r.close(); raise _ErroAnalise("O endereço não retornou uma página de site.")
        buf = b""
        for chunk in r.iter_content(16384):
            buf += chunk
            if len(buf) >= max_bytes:
                break
        r.close()
        raw = buf.decode(r.encoding or "utf-8", errors="ignore")
        titulo = _re.search(r"<title[^>]*>(.*?)</title>", raw, _re.I | _re.S)
        desc = _re.search(r'<meta[^>]+(?:name|property)=["\'](?:description|og:description)["\'][^>]+content=["\'](.*?)["\']', raw, _re.I | _re.S)
        texto = _re.sub(r"(?is)<(script|style|noscript|svg).*?>.*?</\1>", " ", raw)
        texto = _re.sub(r"(?is)<[^>]+>", " ", texto)
        texto = _re.sub(r"&nbsp;|&#160;", " ", texto).replace("&amp;", "&")
        texto = _re.sub(r"\s+", " ", texto).strip()
        links = []
        for m in _SOCIAL_RX.findall(raw):
            m = _limpar_link_social(m)
            if m and m not in links:
                links.append(m)
        if len(texto) < 80 and not titulo:
            raise _ErroAnalise("O site não mostrou conteúdo legível para a leitura automática.")
        return {"url": atual, "titulo": _re.sub(r"<[^>]+>", "", titulo.group(1)).strip()[:240] if titulo else "",
                "descricao": desc.group(1).strip()[:500] if desc else "", "texto": texto[:12000], "links": links[:8]}
    raise _ErroAnalise("O site redireciona demais e não pôde ser lido.")

def _analisar_ia(empresa, segmento, host, pag):
    sistema = ("Você é consultor de presença digital. Responda em português do Brasil, somente JSON válido. "
               "Use APENAS o que está no conteúdo público fornecido. Não invente serviços, preços, números, clientes, "
               "endereços ou redes sociais. Quando algo não aparecer, escreva 'Não identificado no site'.")
    ultimo = None
    for limite in (3600, 1800):
        contexto = {"empresa_informada": empresa, "segmento_informado": segmento, "dominio": host,
                    "titulo": pag["titulo"], "descricao": pag["descricao"], "links_encontrados": pag["links"],
                    "texto_do_site": pag["texto"][:limite]}
        prompt = ('Retorne JSON com exatamente estas chaves, cada uma com texto curto (2 a 4 frases ou itens): '
                  '{"segmento":"","publico":"","servicos":"","presenca":""}. '
                  '"segmento": área de atuação. "publico": para quem a empresa parece vender. '
                  '"servicos": serviços/produtos que aparecem no site, um por linha começando com "- ". '
                  '"presenca": redes e canais encontrados (use só os links fornecidos). '
                  'Dados:\n' + json.dumps(contexto, ensure_ascii=False))
        r = req_ext.post("https://api.groq.com/openai/v1/chat/completions",
                         headers={"Authorization": f"Bearer {GROQ_KEY}", "Content-Type": "application/json"},
                         json={"model": GROQ_MODEL, "reasoning_effort": "low", "temperature": 0.3, "max_tokens": 2500,
                               "response_format": {"type": "json_object"},
                               "messages": [{"role": "system", "content": sistema}, {"role": "user", "content": prompt}]},
                         timeout=45)
        if r.status_code in (413, 429) or (r.status_code >= 400 and "tokens" in r.text.lower()):
            ultimo = r.text[:200]; continue
        if r.status_code >= 400:
            print("[diagnóstico 2027] Groq", r.status_code, r.text[:300], flush=True)
        r.raise_for_status()
        j = json.loads(r.json()["choices"][0]["message"]["content"])
        out = {}
        for k in ("segmento", "publico", "servicos", "presenca"):
            v = j.get(k, "")
            if isinstance(v, list):
                v = "\n".join("- " + str(x) for x in v)
            out[k] = str(v or "").strip()[:900]
        if pag["links"]:   # redes/canais vêm direto do site, sem depender da IA (evita texto repetido ou inventado)
            out["presenca"] = _formatar_presenca(pag["links"])[:900]
        if not any(out.values()):
            raise RuntimeError("A IA não devolveu conteúdo.")
        return out, j
    raise RuntimeError("Limite da IA atingido: " + str(ultimo))

def _falhar_analise(diag_id, mensagem):
    """Marca como erro e DEVOLVE a análise ao cliente (não apaga o registro)."""
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE diagnosticos_2027 SET status='erro', erro=%s WHERE id=%s AND status='processing' RETURNING cliente_id",
                (mensagem[:300], diag_id))
    r = cur.fetchone()
    if r:
        cur.execute("UPDATE clientes_2027 SET analises_usadas = GREATEST(analises_usadas - 1, 0) WHERE id=%s", (r["cliente_id"],))
    conn.commit(); cur.close(); conn.close()

def _rodar_analise(diag_id, cliente_id, lead_id, url, host, empresa, segmento):
    try:
        pag = _buscar_pagina_publica(url)
        dados, bruto = _analisar_ia(empresa, segmento, host, pag)
        conn = get_db(); cur = conn.cursor()
        cur.execute("""UPDATE diagnosticos_2027 SET status='ready', dados=%s, analise_ia=%s, pronto_em=NOW()
                       WHERE id=%s AND status='processing'""", (_Json(dados), _Json({"ia": bruto, "links": pag["links"]}), diag_id))
        if cur.rowcount:
            _lead_merge_2027(cur, lead_id, {"diagnostico": "pronto", "site": url, "segmento": segmento})
        conn.commit(); cur.close(); conn.close()
    except _ErroAnalise as e:
        _falhar_analise(diag_id, f"{e} Sua análise não foi gasta.")
    except Exception as e:
        print("[diagnóstico 2027] erro:", repr(e), flush=True)
        _falhar_analise(diag_id, "Não conseguimos concluir a análise agora. Sua análise não foi gasta; tente novamente em alguns minutos.")

# ─── PÁGINA ──────────────────────────────────────────────────────────────────
@app.route("/2027")
def pagina_2027():
    with open(os.path.join(BASE_DIR, "templates", "leanttro-2027.html"), encoding="utf-8") as f:
        html = f.read()
    return Response(html, mimetype="text/html", headers={"Cache-Control": "no-cache"})

# ─── API DO CLIENTE (/api/2027/...) ──────────────────────────────────────────
@app.route("/api/2027/auth/signup", methods=["POST"])
def c27_signup():
    _mig()
    d = request.get_json(silent=True) or {}
    if d.get("site_comercial") or d.get("website") or d.get("hp"):
        return _erro("Não foi possível criar a conta.", "bot", 400)
    if _bloqueado(("signup", request.remote_addr), 8, 3600):
        return _erro("Muitas tentativas. Tente novamente mais tarde.", "limite-ip", 429)
    nome = _limpa(d.get("nome"), 120)
    email = str(d.get("email") or "").strip().lower()[:160]
    senha = str(d.get("senha") or "")
    if len(_re.findall(r"[A-Za-zÀ-ÿ]", nome)) < 2:
        return _erro("Informe seu nome.", "nome")
    if not _EMAIL_RX.match(email):
        return _erro("Confira o e-mail. Exemplo: nome@empresa.com.br", "email")
    tel = _tel_valido(str(d.get("telefone") or ""))
    if not tel:
        return _erro("Informe um WhatsApp válido com DDD.", "telefone")
    if len(senha) < 8:
        return _erro("A senha precisa ter pelo menos 8 caracteres.", "senha")
    if len(senha.encode()) > 72:
        return _erro("A senha pode ter no máximo 72 caracteres.", "senha")
    at = _attrib(d)
    at["formulario"] = "planejamento-2027"
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("SELECT 1 FROM clientes_2027 WHERE lower(email)=%s", (email,))
        if cur.fetchone():
            return _erro('Já existe uma conta com esse e-mail. Use a aba "Já tenho conta".', "email-existe", 409)
        lead_id = _lead_registrar_2027(cur, nome, email, tel, d.get("consentimento") is True, at)
        senha_hash = bcrypt.hashpw(senha.encode(), bcrypt.gensalt()).decode()
        cur.execute("""INSERT INTO clientes_2027 (lead_id, nome, email, telefone, senha_hash)
                       VALUES (%s,%s,%s,%s,%s) RETURNING *""", (lead_id, nome, email, tel, senha_hash))
        cli = cur.fetchone()
        conn.commit()
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        return _erro('Já existe uma conta com esse e-mail. Use a aba "Já tenho conta".', "email-existe", 409)
    finally:
        cur.close(); conn.close()
    return _cli_resp(jsonify(_user_pub(cli)), cli["id"]), 201

@app.route("/api/2027/auth/login", methods=["POST"])
def c27_login():
    _mig()
    d = request.get_json(silent=True) or {}
    email = str(d.get("email") or "").strip().lower()[:160]
    senha = str(d.get("senha") or "")
    if _bloqueado(("login", request.remote_addr, email), 8, 900):
        return _erro("Muitas tentativas. Aguarde alguns minutos e tente de novo.", "limite-ip", 429)
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM clientes_2027 WHERE lower(email)=%s", (email,))
    cli = cur.fetchone()
    hash_ = (cli["senha_hash"] if cli else _DUMMY_HASH).encode()
    try:
        ok = bcrypt.checkpw(senha.encode()[:72], hash_)
    except Exception:
        ok = False
    if not cli or not ok:
        cur.close(); conn.close()
        return _erro("E-mail ou senha incorretos. Confira e tente de novo.", "login", 401)
    if not cli["ativo"]:
        cur.close(); conn.close()
        return _erro("Esta conta está desativada. Fale com a Leanttro.", "inativa", 403)
    cur.execute("UPDATE clientes_2027 SET ultimo_acesso=NOW() WHERE id=%s", (cli["id"],))
    conn.commit(); cur.close(); conn.close()
    return _cli_resp(jsonify(_user_pub(cli)), cli["id"])

@app.route("/api/2027/auth/logout", methods=["POST"])
def c27_logout():
    resp = jsonify({"ok": True})
    resp.delete_cookie(CLI_COOKIE, path="/")
    return resp

# ─── E-MAIL (SMTP) E SENHA ───────────────────────────────────────────────────
import smtplib as _smtplib
import hashlib as _hashlib
import html as _html
from email.message import EmailMessage as _EmailMessage

def _smtp_cfg():
    """Variáveis: SMTP_SERVER, SMTP_PORT, SMTP_USER, SMTP_PASS e (opcional) SMTP_FROM = remetente verificado."""
    srv = os.environ.get("SMTP_SERVER", "").strip()
    usr = os.environ.get("SMTP_USER", "").strip()
    pwd = os.environ.get("SMTP_PASS", "")
    try:
        porta = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError:
        porta = 587
    if not (srv and usr and pwd):
        return None
    de = (os.environ.get("SMTP_FROM", "") or usr).strip()
    return {"server": srv, "port": porta, "user": usr, "pass": pwd, "from": de}

def _enviar_email(para, assunto, texto, html=None):
    cfg = _smtp_cfg()
    if not cfg:
        print("[e-mail] SMTP não configurado (SMTP_SERVER/SMTP_USER/SMTP_PASS).", flush=True)
        return False
    if "@" not in cfg["from"]:
        print("[e-mail] Defina SMTP_FROM com um remetente válido (ex.: no-reply@leanttro.com).", flush=True)
        return False
    msg = _EmailMessage()
    msg["Subject"] = assunto
    msg["From"] = f"Leanttro <{cfg['from']}>"
    msg["To"] = para
    msg.set_content(texto)
    if html:
        msg.add_alternative(html, subtype="html")
    try:
        if cfg["port"] == 465:
            with _smtplib.SMTP_SSL(cfg["server"], 465, timeout=20) as s:
                s.login(cfg["user"], cfg["pass"]); s.send_message(msg)
        else:
            with _smtplib.SMTP(cfg["server"], cfg["port"], timeout=20) as s:
                s.ehlo(); s.starttls(); s.ehlo(); s.login(cfg["user"], cfg["pass"]); s.send_message(msg)
        return True
    except Exception as e:
        print("[e-mail] falhou:", repr(e), flush=True)
        return False

def _enviar_async(*a, **kw):
    threading.Thread(target=_enviar_email, args=a, kwargs=kw, daemon=True).start()

def _email_html(nome, paragrafos, botao=None):
    esc = _html.escape
    corpo = "".join(f'<p style="margin:0 0 14px;font-size:16px;line-height:1.5">{esc(p)}</p>' for p in paragrafos)
    btn = (f'<p style="margin:22px 0"><a href="{esc(botao[1], quote=True)}" style="background:#6518ee;color:#fff;text-decoration:none;'
           f'font-weight:700;padding:14px 24px;border-radius:12px;display:inline-block">{esc(botao[0])}</a></p>') if botao else ""
    return (f'<div style="font-family:Arial,Helvetica,sans-serif;color:#160d35;max-width:520px;margin:0 auto;padding:24px">'
            f'<p style="font-size:20px;font-weight:700;margin:0 0 18px">Olá, {esc(nome)}.</p>{corpo}{btn}'
            f'<p style="margin:24px 0 0;font-size:13px;color:#70658a">Leanttro · Planejamento 2027</p></div>')

def _validar_senha_nova(senha):
    if len(senha) < 8:
        return "A senha precisa ter pelo menos 8 caracteres."
    if len(senha.encode()) > 72:
        return "A senha pode ter no máximo 72 caracteres."
    return None

def _hash_token(t):
    return _hashlib.sha256(t.encode()).hexdigest()

def _aviso_senha_alterada(cli):
    _enviar_async(cli["email"], "Sua senha foi alterada | Leanttro",
                  f"Olá, {cli['nome']}.\n\nA senha da sua conta Leanttro acabou de ser alterada.\n\n"
                  "Se foi você, não precisa fazer nada. Se não foi, use \"Esqueci minha senha\" na página de login "
                  "e fale com a gente pelo WhatsApp.\n\nLeanttro",
                  _email_html(cli["nome"], ["A senha da sua conta Leanttro acabou de ser alterada.",
                                            "Se foi você, não precisa fazer nada. Se não foi, use \"Esqueci minha senha\" na página de login e fale com a gente pelo WhatsApp."]))

_MSG_ESQUECI = "Se existir uma conta com esse e-mail, enviamos um link para criar uma nova senha. Ele vale por 1 hora. Veja também a caixa de spam."

@app.route("/api/2027/auth/esqueci", methods=["POST"])
def c27_esqueci():
    _mig()
    d = request.get_json(silent=True) or {}
    if d.get("site_comercial") or d.get("website") or d.get("hp"):
        return jsonify({"ok": True, "mensagem": _MSG_ESQUECI})
    email = str(d.get("email") or "").strip().lower()[:160]
    if not _EMAIL_RX.match(email):
        return _erro("Confira o e-mail. Exemplo: nome@empresa.com.br", "email")
    if _bloqueado(("esqueci-ip", request.remote_addr), 10, 3600) or _bloqueado(("esqueci-email", email), 3, 3600):
        return _erro("Muitas tentativas. Tente novamente mais tarde.", "limite-ip", 429)
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, nome, email FROM clientes_2027 WHERE lower(email)=%s AND ativo", (email,))
    cli = cur.fetchone()
    if cli:
        token = secrets.token_urlsafe(32)
        cur.execute("UPDATE reset_senha_2027 SET usado=TRUE WHERE cliente_id=%s AND NOT usado", (cli["id"],))
        cur.execute("""INSERT INTO reset_senha_2027 (cliente_id, token_hash, expira)
                       VALUES (%s,%s,NOW() + INTERVAL '1 hour')""", (cli["id"], _hash_token(token)))
        conn.commit()
        link = f"{_base_url()}/2027?redefinir={token}"
        _enviar_async(cli["email"], "Crie uma nova senha | Leanttro",
                      f"Olá, {cli['nome']}.\n\nRecebemos um pedido para criar uma nova senha na sua conta Leanttro.\n"
                      f"Abra o link abaixo (vale por 1 hora e só pode ser usado uma vez):\n\n{link}\n\n"
                      "Se você não pediu, ignore este e-mail: a sua senha continua a mesma.\n\nLeanttro",
                      _email_html(cli["nome"], ["Recebemos um pedido para criar uma nova senha na sua conta Leanttro.",
                                                "O link vale por 1 hora e só pode ser usado uma vez.",
                                                "Se você não pediu, ignore este e-mail: a sua senha continua a mesma."],
                                  ("Criar nova senha", link)))
    cur.close(); conn.close()
    return jsonify({"ok": True, "mensagem": _MSG_ESQUECI})

@app.route("/api/2027/auth/redefinir", methods=["POST"])
def c27_redefinir():
    _mig()
    d = request.get_json(silent=True) or {}
    token = str(d.get("token") or "")[:100]
    senha = str(d.get("senha") or "")
    if _bloqueado(("redefinir", request.remote_addr), 10, 3600):
        return _erro("Muitas tentativas. Tente novamente mais tarde.", "limite-ip", 429)
    erro = _validar_senha_nova(senha)
    if erro:
        return _erro(erro, "senha")
    conn = get_db(); cur = conn.cursor()
    cur.execute("""UPDATE reset_senha_2027 SET usado=TRUE
                   WHERE token_hash=%s AND NOT usado AND expira > NOW() RETURNING cliente_id""", (_hash_token(token),))
    r = cur.fetchone()
    if not r:
        conn.rollback(); cur.close(); conn.close()
        return _erro("Esse link expirou ou já foi usado. Peça um novo link.", "token")
    novo = bcrypt.hashpw(senha.encode(), bcrypt.gensalt()).decode()
    cur.execute("""UPDATE clientes_2027 SET senha_hash=%s, sessao_desde=%s WHERE id=%s AND ativo RETURNING *""",
                (novo, int(_time.time()), r["cliente_id"]))
    cli = cur.fetchone()
    if not cli:
        conn.rollback(); cur.close(); conn.close()
        return _erro("Esta conta está desativada. Fale com a Leanttro.", "inativa", 403)
    cur.execute("UPDATE reset_senha_2027 SET usado=TRUE WHERE cliente_id=%s AND NOT usado", (cli["id"],))
    conn.commit(); cur.close(); conn.close()
    _aviso_senha_alterada(cli)
    return _cli_resp(jsonify(_user_pub(cli)), cli["id"])

@app.route("/api/2027/senha", methods=["PUT"])
@cliente_required
def c27_trocar_senha():
    cli = request.cliente
    d = request.get_json(silent=True) or {}
    atual = str(d.get("senha_atual") or "")
    nova = str(d.get("senha_nova") or "")
    if _bloqueado(("troca-senha", cli["id"]), 6, 900):
        return _erro("Muitas tentativas. Aguarde alguns minutos e tente de novo.", "limite-ip", 429)
    try:
        ok = bcrypt.checkpw(atual.encode()[:72], cli["senha_hash"].encode())
    except Exception:
        ok = False
    if not ok:
        return _erro("A senha atual não confere.", "senha-atual", 403)
    erro = _validar_senha_nova(nova)
    if erro:
        return _erro(erro, "senha")
    if nova == atual:
        return _erro("A nova senha precisa ser diferente da atual.", "senha")
    novo = bcrypt.hashpw(nova.encode(), bcrypt.gensalt()).decode()
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE clientes_2027 SET senha_hash=%s, sessao_desde=%s WHERE id=%s", (novo, int(_time.time()), cli["id"]))
    cur.execute("UPDATE reset_senha_2027 SET usado=TRUE WHERE cliente_id=%s AND NOT usado", (cli["id"],))
    conn.commit(); cur.close(); conn.close()
    _aviso_senha_alterada(cli)
    return _cli_resp(jsonify({"ok": True}), cli["id"])

@app.route("/api/2027/me", methods=["GET"])
def c27_me():
    r = _cli_atual()
    return jsonify(_user_pub(r) if r else None)

def _diag_json(d, cli):
    iso = lambda x: x.isoformat() if x else None
    return {"status": d["status"], "site": d["site"], "host": d["host"], "empresa": d["empresa"],
            "segmento": d["segmento"], "requestedAt": iso(d["pedido_em"]), "readyAt": iso(d["pronto_em"]),
            "dados": d["dados"] or {}, "savedAt": iso(d["saved_at"]), "erro": ""}

@app.route("/api/2027/diagnostico", methods=["GET"])
@cliente_required
def c27_diagnostico():
    cli = request.cliente
    conn = get_db(); cur = conn.cursor()
    # análise presa (servidor reiniciou no meio): devolve a análise ao cliente
    cur.execute("""UPDATE diagnosticos_2027 SET status='erro',
                      erro='A análise demorou mais do que o esperado. Sua análise não foi gasta; tente novamente.'
                   WHERE cliente_id=%s AND status='processing' AND pedido_em < NOW() - INTERVAL '10 minutes'
                   RETURNING id""", (cli["id"],))
    if cur.fetchone():
        cur.execute("UPDATE clientes_2027 SET analises_usadas = GREATEST(analises_usadas - 1, 0) WHERE id=%s", (cli["id"],))
    conn.commit()
    cur.execute("SELECT * FROM diagnosticos_2027 WHERE cliente_id=%s AND status IN ('processing','ready')", (cli["id"],))
    d = cur.fetchone()
    if d:
        out = _diag_json(d, cli)
    else:
        cur.execute("""SELECT erro FROM diagnosticos_2027 WHERE cliente_id=%s AND status='erro'
                       AND pedido_em > NOW() - INTERVAL '24 hours' ORDER BY id DESC LIMIT 1""", (cli["id"],))
        e = cur.fetchone()
        cur.execute("SELECT rascunho, rascunho_em FROM clientes_2027 WHERE id=%s", (cli["id"],))
        c = cur.fetchone()
        out = {"status": "none", "dados": (c["rascunho"] or {}), "savedAt": c["rascunho_em"].isoformat() if c["rascunho_em"] else None,
               "erro": e["erro"] if e else ""}
    cur.close(); conn.close()
    return jsonify(out)

@app.route("/api/2027/analises", methods=["POST"])
@cliente_required
def c27_analises():
    cli = request.cliente
    d = request.get_json(silent=True) or {}
    empresa = _limpa(d.get("empresa"), 160)
    segmento = _limpa(d.get("segmento"), 160)
    if not empresa:
        return _erro("Informe o nome da sua empresa.", "empresa")
    if not segmento:
        return _erro("Informe o segmento da sua empresa.", "segmento")
    try:
        url, host = _norm_site(d.get("site"))
        _dns_publico(host)
    except _ErroAnalise as e:
        return _erro(str(e), "site-invalido")
    if _bloqueado(("analise", cli["id"]), 6, 3600):
        return _erro("Muitas tentativas. Tente novamente mais tarde.", "limite-ip", 429)
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("SELECT 1 FROM diagnosticos_2027 WHERE cliente_id=%s AND status IN ('processing','ready')", (cli["id"],))
        if cur.fetchone():
            return _erro('Você já solicitou sua análise. Veja o resultado em "Meu diagnóstico".', "ja-solicitou", 409)
        cur.execute("SELECT 1 FROM diagnosticos_2027 WHERE host=%s AND status IN ('processing','ready')", (host,))
        if cur.fetchone():
            return _erro("Esse site já foi analisado. Cada site pode ter só uma análise. Se acha que é um engano, fale com a Leanttro.", "site-duplicado", 409)
        cur.execute("""UPDATE clientes_2027 SET analises_usadas = analises_usadas + 1
                       WHERE id=%s AND analises_usadas < analises_limite RETURNING id""", (cli["id"],))
        if not cur.fetchone():
            return _erro("Você já usou todas as análises disponíveis na sua conta.", "limite", 403)
        cur.execute("""INSERT INTO diagnosticos_2027 (cliente_id, site, host, empresa, segmento, status)
                       VALUES (%s,%s,%s,%s,%s,'processing') RETURNING id""", (cli["id"], url, host, empresa, segmento))
        diag_id = cur.fetchone()["id"]
        _lead_merge_2027(cur, cli["lead_id"], {"diagnostico": "processando", "site": url, "segmento": segmento,
                                               "pedido_em": datetime.utcnow().isoformat() + "Z"}, empresa)
        conn.commit()
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        return _erro("Esse site já foi analisado ou você já solicitou sua análise.", "site-duplicado", 409)
    finally:
        cur.close(); conn.close()
    threading.Thread(target=_rodar_analise, args=(diag_id, cli["id"], cli["lead_id"], url, host, empresa, segmento), daemon=True).start()
    return jsonify({"status": "processing"}), 201

_CAMPOS_DIAG = ("site", "empresa", "segmento", "publico", "servicos", "presenca",
                "faturamento", "precos", "margem", "crescimento")

@app.route("/api/2027/diagnostico/rascunho", methods=["PUT"])
@cliente_required
def c27_rascunho():
    cli = request.cliente
    d = (request.get_json(silent=True) or {}).get("dados")
    if not isinstance(d, dict):
        return _erro("Dados inválidos.", "dados")
    novo = {k: str(d.get(k) or "")[:4000] for k in _CAMPOS_DIAG if k in d}
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, dados FROM diagnosticos_2027 WHERE cliente_id=%s AND status='ready'", (cli["id"],))
    pronto = cur.fetchone()
    if pronto:
        atual = pronto["dados"] if isinstance(pronto["dados"], dict) else {}
        atual.update({k: v for k, v in novo.items() if k not in ("site", "empresa")})
        cur.execute("UPDATE diagnosticos_2027 SET dados=%s, saved_at=NOW() WHERE id=%s RETURNING saved_at", (_Json(atual), pronto["id"]))
    else:
        cur.execute("UPDATE clientes_2027 SET rascunho=%s, rascunho_em=NOW() WHERE id=%s RETURNING rascunho_em AS saved_at", (_Json(novo), cli["id"]))
    r = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    return jsonify({"savedAt": r["saved_at"].isoformat()})

# ─── PLANO DE 90 DIAS (matrizes em post-its + kanban) ────────────────────────
import secrets as _secrets

_PLANO_BLOCOS = {
    "swot":   ("forcas", "fraquezas", "oportunidades", "ameacas"),
    "bcg":    ("estrela", "vaca", "interrogacao", "abacaxi"),
    "canvas": ("segmentos", "proposta", "canais", "relacionamento", "receitas",
               "recursos", "atividades", "parcerias", "custos"),
    "p7":     ("produto", "preco", "praca", "promocao", "pessoas", "processos", "evidencia"),
}
_PLANO_COLUNAS = ("fazer", "andando", "feito")
_PLANO_MAX_NOTAS, _PLANO_MAX_CARTOES = 12, 40

def _plano_id(v=None):
    v = str(v or "")
    return v if _re.fullmatch(r"[A-Za-z0-9]{3,16}", v) else _secrets.token_hex(4)

def _plano_limpar(d):
    """Aceita notas como texto (vindo da IA) ou {id,t} (vindo da tela). Só guarda o que a tela entende."""
    d = d if isinstance(d, dict) else {}
    q_in = d.get("quadros") if isinstance(d.get("quadros"), dict) else {}
    quadros, vistos = {}, set()
    def novo_id(v):
        i = _plano_id(v)
        while i in vistos:
            i = _secrets.token_hex(4)
        vistos.add(i)
        return i
    for m, blocos in _PLANO_BLOCOS.items():
        m_in = q_in.get(m) if isinstance(q_in.get(m), dict) else {}
        quadros[m] = {}
        for b in blocos:
            notas = []
            for n in (m_in.get(b) if isinstance(m_in.get(b), list) else [])[:_PLANO_MAX_NOTAS]:
                t = _limpa(n.get("t") if isinstance(n, dict) else n, 300)
                if t:
                    notas.append({"id": novo_id(n.get("id") if isinstance(n, dict) else None), "t": t})
            quadros[m][b] = notas
    cartoes = []
    c_in = d.get("cartoes") if isinstance(d.get("cartoes"), list) else []
    for c in c_in[:_PLANO_MAX_CARTOES]:
        if not isinstance(c, dict):
            continue
        t = _limpa(c.get("t"), 200)
        if not t:
            continue
        try:
            mes = int(c.get("mes"))
        except (TypeError, ValueError):
            mes = 1
        col = c.get("col") if c.get("col") in _PLANO_COLUNAS else "fazer"
        cartoes.append({"id": novo_id(c.get("id")), "t": t, "mes": min(max(mes, 1), 3), "col": col})
    return {"quadros": quadros, "cartoes": cartoes}

def _plano_ia(empresa, segmento, site, dados):
    sistema = ("Você é consultor de planejamento para pequenas empresas brasileiras. Responda em português do Brasil, "
               "somente JSON válido. Use APENAS as informações fornecidas sobre a empresa. Não invente números, clientes, "
               "preços, concorrentes ou serviços. Quando faltar informação para um item, escreva uma nota curta começando "
               "com 'Preencher:' dizendo o que a pessoa deve completar. Frases curtas, simples, sem jargão.")
    def montar(n):
        ctx = {"empresa": empresa, "segmento": segmento, "site": site,
               **{k: str(dados.get(k) or "")[:n] for k in ("publico", "servicos", "presenca", "faturamento", "precos", "margem", "crescimento")}}
        return json.dumps(ctx, ensure_ascii=False)
    base = ('Monte matrizes de planejamento preenchidas e um plano de ação de 90 dias. Retorne JSON com exatamente esta forma: '
              '{"swot":{"forcas":[],"fraquezas":[],"oportunidades":[],"ameacas":[]},'
              '"bcg":{"estrela":[],"vaca":[],"interrogacao":[],"abacaxi":[]},'
              '"canvas":{"segmentos":[],"proposta":[],"canais":[],"relacionamento":[],"receitas":[],"recursos":[],"atividades":[],"parcerias":[],"custos":[]},'
              '"p7":{"produto":[],"preco":[],"praca":[],"promocao":[],"pessoas":[],"processos":[],"evidencia":[]},'
              '"acoes":[{"t":"","mes":1}]}. '
              'Cada bloco tem 2 a 4 notas, cada nota com no máximo 110 caracteres. '
              'No BCG, cada nota é um serviço ou produto da empresa com o motivo em poucas palavras, usando faturamento, margem e crescimento informados; '
              'se não der para classificar, escreva "Preencher: ...". '
              '"acoes": de 9 a 12 ações concretas, começando por verbo, ligadas às fraquezas e oportunidades, '
              'com 3 a 4 ações em cada mês (mes = 1, 2 ou 3); o mês 1 traz as vitórias mais rápidas. '
              'Dados da empresa:\n')
    ultimo = None
    for limite in (900, 400):
        r = req_ext.post("https://api.groq.com/openai/v1/chat/completions",
                         headers={"Authorization": f"Bearer {GROQ_KEY}", "Content-Type": "application/json"},
                         json={"model": GROQ_MODEL, "reasoning_effort": "low", "temperature": 0.4, "max_tokens": 4000,
                               "response_format": {"type": "json_object"},
                               "messages": [{"role": "system", "content": sistema},
                                            {"role": "user", "content": base + montar(limite)}]},
                         timeout=60)
        if r.status_code in (413, 429) or (r.status_code >= 400 and "tokens" in r.text.lower()):
            ultimo = r.text[:200]; continue
        if r.status_code >= 400:
            print("[plano 2027] Groq", r.status_code, r.text[:300], flush=True)
        r.raise_for_status()
        j = json.loads(r.json()["choices"][0]["message"]["content"])
        acoes = j.get("acoes") if isinstance(j.get("acoes"), list) else []
        bruto = {"quadros": {m: j.get(m) for m in _PLANO_BLOCOS},
                 "cartoes": [{"t": (a.get("t") if isinstance(a, dict) else a), "mes": (a.get("mes") if isinstance(a, dict) else 1),
                              "col": "fazer"} for a in acoes]}
        out = _plano_limpar(bruto)
        if not out["cartoes"] and not any(n for m in out["quadros"].values() for n in m.values()):
            raise RuntimeError("A IA não devolveu conteúdo.")
        return out
    raise RuntimeError("Limite da IA atingido: " + str(ultimo))

def _rodar_plano(plano_id, empresa, segmento, site, dados):
    try:
        out = _plano_ia(empresa, segmento, site, dados)
        conn = get_db(); cur = conn.cursor()
        cur.execute("""UPDATE planos_2027 SET status='ready', dados=%s, pronto_em=NOW()
                       WHERE id=%s AND status='processing'""", (_Json(out), plano_id))
        conn.commit(); cur.close(); conn.close()
    except Exception as e:
        print("[plano 2027] erro:", repr(e), flush=True)
        conn = get_db(); cur = conn.cursor()
        cur.execute("UPDATE planos_2027 SET status='erro', erro=%s WHERE id=%s AND status='processing'",
                    ("Não conseguimos montar o plano agora. Tente de novo em alguns minutos.", plano_id))
        conn.commit(); cur.close(); conn.close()

@app.route("/api/2027/plano", methods=["GET"])
@cliente_required
def c27_plano():
    cli = request.cliente
    conn = get_db(); cur = conn.cursor()
    cur.execute("""UPDATE planos_2027 SET status='erro',
                      erro='O plano demorou mais do que o esperado. Tente gerar de novo.'
                   WHERE cliente_id=%s AND status='processing' AND pedido_em < NOW() - INTERVAL '10 minutes'""", (cli["id"],))
    conn.commit()
    cur.execute("SELECT * FROM planos_2027 WHERE cliente_id=%s", (cli["id"],))
    p = cur.fetchone()
    cur.close(); conn.close()
    if not p:
        return jsonify({"status": "none"})
    return jsonify({"status": p["status"], "dados": p["dados"] or {}, "erro": p["erro"] or "",
                    "savedAt": p["saved_at"].isoformat() if p["saved_at"] else None})

@app.route("/api/2027/plano/gerar", methods=["POST"])
@cliente_required
def c27_plano_gerar():
    cli = request.cliente
    if _bloqueado(("plano", cli["id"]), 4, 3600):
        return _erro("Muitas tentativas. Tente novamente mais tarde.", "limite-ip", 429)
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("SELECT empresa, segmento, site, dados FROM diagnosticos_2027 WHERE cliente_id=%s AND status='ready'", (cli["id"],))
        d = cur.fetchone()
        if not d:
            return _erro("Revise o seu diagnóstico antes de montar o plano.", "sem-diagnostico", 409)
        cur.execute("""INSERT INTO planos_2027 (cliente_id, status) VALUES (%s, 'processing')
                       ON CONFLICT (cliente_id) DO UPDATE SET status='processing', erro='', pedido_em=NOW()
                       WHERE planos_2027.status='erro' RETURNING id""", (cli["id"],))
        novo = cur.fetchone()
        if not novo:
            return _erro("O seu plano já foi criado. Abra a tela para editar.", "ja-existe", 409)
        conn.commit()
    finally:
        cur.close(); conn.close()
    dados = d["dados"] if isinstance(d["dados"], dict) else {}
    threading.Thread(target=_rodar_plano, args=(novo["id"], d["empresa"], d["segmento"], d["site"], dados), daemon=True).start()
    return jsonify({"status": "processing"}), 201

@app.route("/api/2027/plano", methods=["PUT"])
@cliente_required
def c27_plano_salvar():
    cli = request.cliente
    dados = (request.get_json(silent=True) or {}).get("dados")
    if not isinstance(dados, dict):
        return _erro("Dados inválidos.", "dados")
    limpo = _plano_limpar(dados)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""UPDATE planos_2027 SET dados=%s, saved_at=NOW()
                   WHERE cliente_id=%s AND status='ready' RETURNING saved_at""", (_Json(limpo), cli["id"]))
    r = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if not r:
        return _erro("O plano ainda não está pronto.", "sem-plano", 409)
    return jsonify({"savedAt": r["saved_at"].isoformat()})

@app.route("/api/2027/avisos", methods=["GET"])
def c27_avisos():
    _mig()
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, titulo, texto, data FROM avisos_2027 WHERE ativo ORDER BY data DESC, id DESC LIMIT 20")
    rows = cur.fetchall()
    cur.close(); conn.close()
    return jsonify([{"id": "n%s" % r["id"], "titulo": r["titulo"], "texto": r["texto"],
                     "data": r["data"].isoformat() if r["data"] else ""} for r in rows])

# ─── ADMIN: clientes 2027 e avisos (sem rotas de exclusão; use "ativo") ──────
@app.route("/admin/clientes2027", methods=["GET"])
@token_required
def admin_c27_lista():
    _mig()
    conn = get_db(); cur = conn.cursor()
    cur.execute("""SELECT c.id, c.lead_id, c.nome, c.email, c.telefone, c.analises_limite, c.analises_usadas, c.ativo,
                          c.ultimo_acesso, c.criado_em,
                          l.origem, l.formulario, l.utm_campaign,
                          d.status AS diag_status, d.site, d.empresa, d.segmento, d.pronto_em
                   FROM clientes_2027 c
                   LEFT JOIN leads l ON l.id = c.lead_id
                   LEFT JOIN LATERAL (SELECT * FROM diagnosticos_2027 WHERE cliente_id = c.id ORDER BY id DESC LIMIT 1) d ON TRUE
                   ORDER BY c.id DESC""")
    rows = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(rows))

@app.route("/admin/clientes2027/<int:cid>", methods=["GET"])
@token_required
def admin_c27_detalhe(cid):
    conn = get_db(); cur = conn.cursor()
    cur.execute("""SELECT id, lead_id, nome, email, telefone, analises_limite, analises_usadas, ativo,
                          rascunho, rascunho_em, ultimo_acesso, criado_em FROM clientes_2027 WHERE id=%s""", (cid,))
    c = cur.fetchone()
    if not c:
        cur.close(); conn.close()
        return _erro("Cliente não encontrado.", "nao-encontrado", 404)
    cur.execute("""SELECT id, site, host, empresa, segmento, status, dados, erro, pedido_em, pronto_em, saved_at
                   FROM diagnosticos_2027 WHERE cliente_id=%s ORDER BY id DESC""", (cid,))
    diags = cur.fetchall()
    cur.close(); conn.close()
    return jsonify({"cliente": c, "diagnosticos": list(diags)})

@app.route("/admin/clientes2027/<int:cid>", methods=["PUT"])
@token_required
def admin_c27_editar(cid):
    d = request.get_json(silent=True) or {}
    try:
        limite = max(0, min(100, int(d.get("analises_limite"))))
    except Exception:
        return _erro("Limite inválido.", "limite")
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE clientes_2027 SET analises_limite=%s, ativo=%s WHERE id=%s",
                (limite, bool(d.get("ativo", True)), cid))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})

@app.route("/admin/avisos2027", methods=["GET"])
@token_required
def admin_av27_lista():
    _mig()
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM avisos_2027 ORDER BY data DESC, id DESC")
    rows = cur.fetchall()
    cur.close(); conn.close()
    return jsonify(list(rows))

def _aviso_campos(d):
    titulo = _limpa(d.get("titulo"), 120); texto = _limpa(d.get("texto"), 600)
    try:
        data = _dt.date.fromisoformat(str(d.get("data") or "")[:10])
    except Exception:
        data = _dt.date.today()
    return titulo, texto, data, bool(d.get("ativo", True))

@app.route("/admin/avisos2027", methods=["POST"])
@token_required
def admin_av27_criar():
    titulo, texto, data, ativo = _aviso_campos(request.get_json(silent=True) or {})
    if not titulo:
        return _erro("Informe o título.", "titulo")
    conn = get_db(); cur = conn.cursor()
    cur.execute("INSERT INTO avisos_2027 (titulo, texto, data, ativo) VALUES (%s,%s,%s,%s) RETURNING id", (titulo, texto, data, ativo))
    novo = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return jsonify({"id": novo}), 201

@app.route("/admin/avisos2027/<int:aid>", methods=["PUT"])
@token_required
def admin_av27_editar(aid):
    titulo, texto, data, ativo = _aviso_campos(request.get_json(silent=True) or {})
    if not titulo:
        return _erro("Informe o título.", "titulo")
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE avisos_2027 SET titulo=%s, texto=%s, data=%s, ativo=%s WHERE id=%s", (titulo, texto, data, ativo, aid))
    conn.commit(); cur.close(); conn.close()
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG", "false").lower() == "true")
