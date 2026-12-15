<?php
/**
 * proxy.php — mini-proxy para os resultados das Loterias da Caixa
 *
 * Busca os dados nas APIs da Caixa e em provedores alternativos pelo servidor,
 * guarda em cache em disco (pasta cache_loteria, arquivos <jogo>_<concurso>.json,
 * ex.: megasena_2800.json) e devolve um JSON enxuto.
 *
 * Uso:
 *   proxy.php?jogo=megasena&concurso=ultimo
 *   proxy.php?jogo=lotofacil&concurso=3000
 *   Jogos aceitos: megasena, lotofacil, lotomania, quina, duplasena, timemania, loteca, federal
 *
 * Coloque este arquivo na MESMA pasta do index.html, no seu site (https).
 */

header('Content-Type: application/json; charset=utf-8');
header('Access-Control-Allow-Origin: *');
header('Cache-Control: no-store');

$JOGOS = ['megasena', 'lotofacil', 'lotomania', 'quina', 'duplasena', 'timemania', 'loteca', 'federal'];

$jogo = isset($_GET['jogo']) ? $_GET['jogo'] : '';
$conc = isset($_GET['concurso']) ? $_GET['concurso'] : 'ultimo';

if (!in_array($jogo, $JOGOS, true)) {
    http_response_code(400);
    echo json_encode(['erro' => 'jogo inválido']);
    exit;
}
if ($conc !== 'ultimo' && !ctype_digit($conc)) {
    http_response_code(400);
    echo json_encode(['erro' => 'concurso inválido']);
    exit;
}

// ── Cache em disco ──────────────────────────────────────────────────────────
$dir = __DIR__ . '/cache_loteria';
if (!is_dir($dir)) { @mkdir($dir, 0755, true); }

// Lista os concursos deste jogo já gravados em cache_loteria (usado pelo index.html)
if (isset($_GET['listar'])) {
    $nums = [];
    foreach (glob($dir . '/' . $jogo . '_*.json') ?: [] as $f) {
        if (preg_match('/^' . preg_quote($jogo, '/') . '_(\d+)\.json$/', basename($f), $m)) { $nums[] = (int)$m[1]; }
    }
    sort($nums);
    echo json_encode(['jogo' => $jogo, 'concursos' => $nums]);
    exit;
}

$file = $dir . '/' . $jogo . '_' . $conc . '.json';
$ttl  = ($conc === 'ultimo') ? 1800 : 0; // "ultimo": 30 min · concurso fixo: para sempre

$debug = isset($_GET['debug']);
if (is_file($file) && ($ttl === 0 || (time() - filemtime($file)) < $ttl)) {
    $conteudo = file_get_contents($file);
    if ($conc === 'ultimo') {
        // Autocorreção: se o "ultimo" está em cache mas o arquivo <jogo>_<n>.json não existe, cria agora
        $c = json_decode($conteudo, true);
        if (is_array($c) && !empty($c['concurso'])) {
            $arq = $dir . '/' . $jogo . '_' . (int)$c['concurso'] . '.json';
            if (!is_file($arq)) { @file_put_contents($arq, $conteudo, LOCK_EX); }
        }
    }
    echo $conteudo;
    exit;
}

// ── Busca na Caixa ──────────────────────────────────────────────────────────
function buscar($url, $verificarSsl) {
    $ch = curl_init($url);
    $headers = ['Accept: application/json'];
    if (strpos($url, 'servicebus2.caixa.gov.br') !== false) {
        $headers[] = 'Referer: https://loterias.caixa.gov.br/';
        $headers[] = 'Origin: https://loterias.caixa.gov.br';
    }
    curl_setopt_array($ch, [
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_FOLLOWLOCATION => true,
        CURLOPT_TIMEOUT        => 20,
        CURLOPT_CONNECTTIMEOUT => 10,
        CURLOPT_HTTP_VERSION   => CURL_HTTP_VERSION_1_1,
        CURLOPT_SSL_VERIFYPEER => $verificarSsl,
        CURLOPT_SSL_VERIFYHOST => $verificarSsl ? 2 : 0,
        CURLOPT_HTTPHEADER     => $headers,
        CURLOPT_USERAGENT      => 'Mozilla/5.0 (compatible; LotoStatsProxy/1.0)',
    ]);
    $corpo  = curl_exec($ch);
    $status = curl_getinfo($ch, CURLINFO_HTTP_CODE);
    $errno  = curl_errno($ch);
    $erro   = curl_error($ch);
    curl_close($ch);
    return [$corpo, $status, $errno, $erro];
}

function adaptarRespostaAlternativa($dados) {
    if (!is_array($dados) || empty($dados['concurso'])) { return $dados; }

    $dados['numero'] = $dados['concurso'];
    $dados['dataApuracao'] = isset($dados['data']) ? $dados['data'] : '';
    $dados['acumulado'] = !empty($dados['acumulou']);
    $dados['listaDezenas'] = isset($dados['dezenas']) ? $dados['dezenas'] : [];
    $dados['dezenasSorteadasOrdemSorteio'] = isset($dados['dezenasOrdemSorteio'])
        ? $dados['dezenasOrdemSorteio']
        : [];
    $dados['nomeTimeCoracaoMesSorte'] = isset($dados['timeCoracao']) ? $dados['timeCoracao'] : '';

    if (isset($dados['loteria']) && $dados['loteria'] === 'duplasena') {
        if (count($dados['dezenasSorteadasOrdemSorteio']) < 12) { return null; }
        $dados['listaDezenas'] = array_slice($dados['dezenasSorteadasOrdemSorteio'], 0, 6);
        $dados['listaDezenasSegundoSorteio'] = array_slice($dados['dezenasSorteadasOrdemSorteio'], 6, 6);
    }

    return $dados;
}

$url = 'https://servicebus2.caixa.gov.br/portaldeloterias/api/' . $jogo
     . ($conc === 'ultimo' ? '' : '/' . $conc);

list($corpo, $status, $errno, $erro) = buscar($url, true);

// A Caixa às vezes serve a cadeia de certificados incompleta (erro 60/77).
// Como são dados públicos e somente leitura, tenta de novo sem verificar o SSL.
if ($corpo === false && in_array($errno, [60, 77, 35], true)) {
    list($corpo, $status, $errno, $erro) = buscar($url, false);
}

$dados = ($corpo !== false && $status === 200) ? json_decode($corpo, true) : null;

if (!is_array($dados) || empty($dados['numero'])) {
    // Algumas hospedagens recebem erro da Caixa; tenta o provedor alternativo
    // também usado pelo frontend, mantendo a consulta do lado do servidor.
    $urlAlternativa = 'https://api.guidi.dev.br/loteria/' . $jogo
                    . ($conc === 'ultimo' ? '/ultimo' : '/' . $conc);
    list($corpoAlternativo, $statusAlternativo, $errnoAlternativo, $erroAlternativo) = buscar($urlAlternativa, true);
    $dados = ($corpoAlternativo !== false && $statusAlternativo === 200)
        ? json_decode($corpoAlternativo, true)
        : null;

    if (!is_array($dados) || empty($dados['numero'])) {
        // Este provedor não oferece Loteca; os demais jogos desta lista são cobertos.
        if (in_array($jogo, ['duplasena', 'timemania', 'federal'], true)) {
            $contest = $conc === 'ultimo' ? 'latest' : $conc;
            $urlHeroku = 'https://loteriascaixa-api.herokuapp.com/api/' . $jogo . '/' . $contest;
            list($corpoHeroku, $statusHeroku, $errnoHeroku, $erroHeroku) = buscar($urlHeroku, true);
            $dados = ($corpoHeroku !== false && $statusHeroku === 200)
                ? adaptarRespostaAlternativa(json_decode($corpoHeroku, true))
                : null;
            if (!is_array($dados) || empty($dados['numero'])) {
                $statusAlternativo = $statusHeroku;
                $erroAlternativo = $erroHeroku ?: $erroAlternativo;
            }
        }
    }

    if (!is_array($dados) || empty($dados['numero'])) {
        // Falhou: se houver cache antigo, devolve ele em vez de erro
        if (is_file($file)) { readfile($file); exit; }
        $status = $statusAlternativo;
        $erro = $erroAlternativo ?: $erro;
        http_response_code($status >= 400 && $status < 600 ? $status : 502);
        echo json_encode(['erro' => 'falha ao consultar as APIs de loteria', 'http' => $status, 'detalhe' => $erro]);
        exit;
    }
}

// ── Resposta enxuta ─────────────────────────────────────────────────────────
$saida = [
    'concurso'              => $dados['numero'],
    'dataApuracao'          => isset($dados['dataApuracao']) ? $dados['dataApuracao'] : '',
    'listaDezenas'          => isset($dados['listaDezenas']) ? $dados['listaDezenas'] : [],
    'acumulado'             => !empty($dados['acumulado']),
    'valorEstimadoProximoConcurso' => isset($dados['valorEstimadoProximoConcurso']) ? $dados['valorEstimadoProximoConcurso'] : 0,
];

// Campos extras de alguns jogos: 2º sorteio (Dupla-Sena), Time do Coração (Timemania),
// jogos e placares (Loteca) e bilhetes (Federal)
foreach (['listaDezenasSegundoSorteio', 'nomeTimeCoracaoMesSorte', 'listaResultadoEquipeEsportiva', 'dezenasSorteadasOrdemSorteio'] as $campo) {
    if (!empty($dados[$campo])) { $saida[$campo] = $dados[$campo]; }
}
if ($jogo === 'duplasena') {
    $l1 = isset($saida['listaDezenas']) ? array_values($saida['listaDezenas']) : [];
    $l2 = isset($saida['listaDezenasSegundoSorteio']) ? array_values($saida['listaDezenasSegundoSorteio']) : [];
    $ordem = isset($saida['dezenasSorteadasOrdemSorteio']) ? array_values($saida['dezenasSorteadasOrdemSorteio']) : [];
    if (count($l1) >= 12) {                       // provedor mandou os 12 números juntos
        $l2 = array_slice($l1, 6, 6); $l1 = array_slice($l1, 0, 6);
    } elseif ((count($l1) < 6 || count($l2) < 6) && count($ordem) >= 12) {
        $l1 = array_slice($ordem, 0, 6); $l2 = array_slice($ordem, 6, 6);
    }
    $saida['listaDezenas'] = $l1;
    if ($l2) { $saida['listaDezenasSegundoSorteio'] = $l2; }
}
$json = json_encode($saida, JSON_UNESCAPED_UNICODE);

// ── Guarda o resultado vindo da Caixa em cache_loteria ──────────────────────
// Sempre no padrão <jogo>_<numero do sorteio>.json (ex.: megasena_2800.json),
// usando o número REAL do sorteio devolvido pela Caixa. Assim, mesmo uma
// consulta "ultimo" deixa o arquivo do sorteio correspondente salvo.
if (!empty($saida['listaDezenas']) || !empty($saida['listaResultadoEquipeEsportiva']) || !empty($saida['dezenasSorteadasOrdemSorteio'])) {
    $numero = (string)(int)$dados['numero'];
    $gravou = null;
    if ($conc === 'ultimo' || $conc === $numero) {
        $gravou = @file_put_contents($dir . '/' . $jogo . '_' . $numero . '.json', $json, LOCK_EX);
        if ($gravou === false) { error_log("proxy.php: falha ao gravar $dir/{$jogo}_{$numero}.json"); }
    }
    if ($conc === 'ultimo') {
        @file_put_contents($file, $json, LOCK_EX); // cópia "ultimo" (expira em 30 min)
    }
    if ($debug) {
        echo json_encode(['pasta' => $dir, 'existe' => is_dir($dir), 'gravavel' => is_writable($dir),
                          'arquivo' => $jogo . '_' . $numero . '.json', 'bytes_gravados' => $gravou,
                          'resultado' => json_decode($json, true)], JSON_UNESCAPED_UNICODE);
        exit;
    }
} elseif ($debug) {
    echo json_encode(['aviso' => 'resultado sem dezenas — nada foi gravado', 'bruto' => $dados], JSON_UNESCAPED_UNICODE);
    exit;
}
echo $json;
