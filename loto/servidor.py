#!/usr/bin/env python3
"""
servidor.py — servidor local do LotoStatsAI

Serve o index.html em http://localhost:8000 e responde em /proxy.php,
buscando os resultados nas APIs da Caixa (e em provedores alternativos) pelo
seu computador (sem CORS no navegador) e guardando em cache na pasta
"cache_loteria" (arquivos <jogo>_<concurso>.json, ex.: duplasena_2800.json). Os jogos
salvos pelo Gerador IA ficam em "jogos_salvos.json" e continuam disponíveis
entre reinicializações e sessões diferentes do navegador.

Jogos aceitos: megasena, lotofacil, lotomania, quina, duplasena, timemania, loteca, federal

Uso:  python servidor.py        (Windows: py servidor.py)
Pare com Ctrl+C.
Só usa a biblioteca padrão do Python 3 — nada para instalar.
"""

import json
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PORTA = 8000
PASTA = Path(__file__).resolve().parent
CACHE = PASTA / "cache_loteria"
JOGOS_SALVOS = PASTA / "jogos_salvos.json"
JOGOS_SALVOS_LOCK = threading.Lock()
JOGOS = {"megasena", "lotofacil", "lotomania", "quina", "duplasena", "timemania", "loteca", "federal"}
TTL_ULTIMO = 30 * 60  # segundos; concursos fixos ficam em cache para sempre
URL_CAIXA = "https://servicebus2.caixa.gov.br/portaldeloterias/api/"
URL_GUIDI = "https://api.guidi.dev.br/loteria/"
URL_HEROKU = "https://loteriascaixa-api.herokuapp.com/api/"
# Campos extras de alguns jogos: 2º sorteio (Dupla-Sena), Time do Coração (Timemania),
# jogos e placares (Loteca) e bilhetes (Federal)
CAMPOS_EXTRAS = (
    "listaDezenasSegundoSorteio",
    "nomeTimeCoracaoMesSorte",
    "listaResultadoEquipeEsportiva",
    "dezenasSorteadasOrdemSorteio",
)


def buscar(url, verificar_ssl=True):
    """Faz o GET. Se o certificado falhar (cadeia incompleta), tenta sem verificar."""
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 (LotoStatsLocal/1.0)"}
    if "servicebus2.caixa.gov.br" in url:
        headers["Referer"] = "https://loterias.caixa.gov.br/"
        headers["Origin"] = "https://loterias.caixa.gov.br"
    req = urllib.request.Request(url, headers=headers)
    ctx = None
    if not verificar_ssl:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (ssl.SSLError, urllib.error.URLError) as e:
        motivo = getattr(e, "reason", e)
        if verificar_ssl and (isinstance(motivo, ssl.SSLError) or isinstance(e, ssl.SSLError)):
            # Dados públicos e somente leitura: repete sem verificar o SSL.
            return buscar(url, False)
        return 0, str(motivo).encode()
    except Exception as e:
        return 0, str(e).encode()


def carregar_json(status, corpo):
    if status != 200:
        return None
    try:
        return json.loads(corpo)
    except ValueError:
        return None


def numero_do_concurso(d):
    if not isinstance(d, dict):
        return None
    n = d.get("numero") or d.get("concurso")
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def adaptar_resposta_alternativa(d):
    """Converte o formato do provedor alternativo (heroku) para o formato da Caixa."""
    if not isinstance(d, dict) or not d.get("concurso"):
        return d
    d["numero"] = d["concurso"]
    d["dataApuracao"] = d.get("data", "")
    d["acumulado"] = bool(d.get("acumulou"))
    d["listaDezenas"] = d.get("dezenas", [])
    d["dezenasSorteadasOrdemSorteio"] = d.get("dezenasOrdemSorteio", [])
    d["nomeTimeCoracaoMesSorte"] = d.get("timeCoracao", "")
    if d.get("loteria") == "duplasena":
        ordem = d["dezenasSorteadasOrdemSorteio"]
        if len(ordem) < 12:
            return None
        d["listaDezenas"] = ordem[:6]
        d["listaDezenasSegundoSorteio"] = ordem[6:12]
    return d


def enxugar(d, jogo):
    saida = {
        "concurso": numero_do_concurso(d),
        "dataApuracao": d.get("dataApuracao", ""),
        "listaDezenas": d.get("listaDezenas", []),
        "acumulado": bool(d.get("acumulado")),
        "valorEstimadoProximoConcurso": d.get("valorEstimadoProximoConcurso", 0),
    }
    for campo in CAMPOS_EXTRAS:
        if d.get(campo):
            saida[campo] = d[campo]
    if jogo == "duplasena":
        l1 = list(saida.get("listaDezenas") or [])
        l2 = list(saida.get("listaDezenasSegundoSorteio") or [])
        ordem = list(saida.get("dezenasSorteadasOrdemSorteio") or [])
        if len(l1) >= 12:                      # provedor mandou os 12 números juntos
            l2, l1 = l1[6:12], l1[:6]
        elif (len(l1) < 6 or len(l2) < 6) and len(ordem) >= 12:
            l1, l2 = ordem[:6], ordem[6:12]
        saida["listaDezenas"] = l1
        if l2:
            saida["listaDezenasSegundoSorteio"] = l2
    return saida


def tem_resultado(saida):
    return bool(saida.get("listaDezenas") or saida.get("listaResultadoEquipeEsportiva")
                or saida.get("dezenasSorteadasOrdemSorteio"))


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PASTA), **kwargs)

    def _json(self, status, obj=None, raw=None):
        corpo = raw if raw is not None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(corpo)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/jogos-salvos":
            with JOGOS_SALVOS_LOCK:
                try:
                    jogos = json.loads(JOGOS_SALVOS.read_text(encoding="utf-8")) if JOGOS_SALVOS.is_file() else []
                    if not isinstance(jogos, list):
                        jogos = []
                except (OSError, ValueError):
                    jogos = []
            return self._json(200, {"jogos": jogos, "existe": JOGOS_SALVOS.is_file()})
        if url.path == "/proxy.php":
            return self.proxy(parse_qs(url.query))
        return super().do_GET()

    def do_POST(self):
        if urlparse(self.path).path != "/api/jogos-salvos":
            return self._json(404, {"erro": "rota não encontrada"})
        try:
            tamanho = int(self.headers.get("Content-Length", "0"))
            if tamanho <= 0 or tamanho > 2_000_000:
                return self._json(413, {"erro": "tamanho inválido"})
            dados = json.loads(self.rfile.read(tamanho).decode("utf-8"))
            jogos = dados.get("jogos") if isinstance(dados, dict) else None
            if not isinstance(jogos, list) or len(jogos) > 5000:
                return self._json(400, {"erro": "lista de jogos inválida"})
            validos = []
            for jogo in jogos:
                if not isinstance(jogo, dict):
                    continue
                game = jogo.get("game")
                nums = jogo.get("nums")
                gid = jogo.get("id")
                if game not in JOGOS or not isinstance(nums, list) or len(nums) > 100:
                    continue
                if not all(isinstance(n, int) and not isinstance(n, bool) for n in nums):
                    continue
                if not isinstance(gid, (int, str)):
                    continue
                validos.append({"id": gid, "game": game, "nums": nums,
                                "date": str(jogo.get("date", ""))[:40]})
            corpo = json.dumps(validos, ensure_ascii=False, indent=2)
            with JOGOS_SALVOS_LOCK:
                temporario = JOGOS_SALVOS.with_suffix(".json.tmp")
                temporario.write_text(corpo, encoding="utf-8")
                temporario.replace(JOGOS_SALVOS)
            return self._json(200, {"ok": True, "total": len(validos)})
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"erro": "JSON inválido"})
        except OSError as e:
            print(f"[jogos] não foi possível salvar: {e}")
            return self._json(500, {"erro": "não foi possível gravar os jogos"})

    def proxy(self, q):
        jogo = (q.get("jogo") or [""])[0]
        conc = (q.get("concurso") or ["ultimo"])[0]
        debug = "debug" in q
        if jogo not in JOGOS:
            return self._json(400, {"erro": "jogo inválido"})
        if conc != "ultimo" and not (conc.isascii() and conc.isdigit()):
            return self._json(400, {"erro": "concurso inválido"})

        CACHE.mkdir(exist_ok=True)
        if "listar" in q:  # lista os concursos deste jogo já gravados em cache_loteria
            nums = sorted(int(a.stem.split("_", 1)[1]) for a in CACHE.glob(f"{jogo}_*.json")
                          if a.stem.split("_", 1)[1].isdigit())
            return self._json(200, {"jogo": jogo, "concursos": nums})
        arq = CACHE / f"{jogo}_{conc}.json"
        if arq.is_file():
            idade = time.time() - arq.stat().st_mtime
            if conc != "ultimo" or idade < TTL_ULTIMO:
                conteudo = arq.read_bytes()
                if conc == "ultimo":
                    # Autocorreção: se o "ultimo" está em cache mas <jogo>_<n>.json não existe, cria agora
                    try:
                        n = int(json.loads(conteudo).get("concurso") or 0)
                    except (ValueError, AttributeError, TypeError):
                        n = 0
                    if n:
                        destino = CACHE / f"{jogo}_{n}.json"
                        if not destino.is_file():
                            destino.write_bytes(conteudo)
                return self._json(200, raw=conteudo)

        # 1) API oficial da Caixa
        url = URL_CAIXA + jogo + ("" if conc == "ultimo" else f"/{conc}")
        status, corpo = buscar(url)
        dados = carregar_json(status, corpo)
        detalhe = corpo.decode("utf-8", "ignore")[:200] if status == 0 else ""

        # 2) Provedor alternativo (api.guidi.dev.br)
        if numero_do_concurso(dados) is None:
            url_alt = URL_GUIDI + jogo + ("/ultimo" if conc == "ultimo" else f"/{conc}")
            status_alt, corpo_alt = buscar(url_alt)
            dados = carregar_json(status_alt, corpo_alt)
            if status_alt:
                status = status_alt
            if status_alt == 0:
                detalhe = corpo_alt.decode("utf-8", "ignore")[:200] or detalhe

            # 3) Outro provedor (não oferece Loteca)
            if numero_do_concurso(dados) is None and jogo in ("duplasena", "timemania", "federal"):
                contest = "latest" if conc == "ultimo" else conc
                status_h, corpo_h = buscar(f"{URL_HEROKU}{jogo}/{contest}")
                dados = adaptar_resposta_alternativa(carregar_json(status_h, corpo_h))
                if numero_do_concurso(dados) is None:
                    status = status_h or status
                    if status_h == 0:
                        detalhe = corpo_h.decode("utf-8", "ignore")[:200] or detalhe

        if numero_do_concurso(dados) is None:
            if arq.is_file():  # falhou: devolve cache antigo, se houver
                return self._json(200, raw=arq.read_bytes())
            http = status if 400 <= status < 600 else 502
            print(f"[proxy] falha {jogo}/{conc}: HTTP {status} {detalhe}")
            return self._json(http, {"erro": "falha ao consultar as APIs de loteria", "http": status, "detalhe": detalhe})

        saida = enxugar(dados, jogo)
        corpo_saida = json.dumps(saida, ensure_ascii=False).encode("utf-8")

        # Guarda em cache_loteria no padrão <jogo>_<numero REAL do sorteio>.json
        gravado = None
        if tem_resultado(saida):
            numero = saida["concurso"]
            if conc == "ultimo" or conc == str(numero):
                try:
                    gravado = (CACHE / f"{jogo}_{numero}.json").write_bytes(corpo_saida)
                except OSError as e:
                    print(f"[proxy] não foi possível gravar {jogo}_{numero}.json: {e}")
            if conc == "ultimo":
                try:
                    arq.write_bytes(corpo_saida)  # cópia "ultimo" (expira em 30 min)
                except OSError:
                    pass
            if debug:
                return self._json(200, {"pasta": str(CACHE), "arquivo": f"{jogo}_{numero}.json",
                                        "bytes_gravados": gravado, "resultado": saida})
        elif debug:
            return self._json(200, {"aviso": "resultado sem dezenas — nada foi gravado", "bruto": dados})
        return self._json(200, raw=corpo_saida)

    def log_message(self, fmt, *args):
        if "/proxy.php" not in (args[0] if args else ""):  # evita poluir o terminal
            super().log_message(fmt, *args)


def main():
    if not (PASTA / "index.html").is_file():
        sys.exit("index.html não encontrado ao lado do servidor.py")
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORTA), Handler)  # só aceita conexões deste computador
    except OSError:
        sys.exit(f"A porta {PORTA} já está em uso. Feche o outro servidor ou mude PORTA no servidor.py.")
    endereco = f"http://localhost:{PORTA}/index.html"
    print(f"LotoStatsAI rodando em {endereco}\nPressione Ctrl+C para parar.")
    threading.Timer(0.8, lambda: webbrowser.open(endereco)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrado.")


if __name__ == "__main__":
    main()
