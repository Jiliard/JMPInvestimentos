/* =============================================================================
   JMP INVESTIMENTOS - FRONT-END
   1. Configuração e formatação   2. Balão de ajuda   3. Status da B3
   4. Ranking, filtros e colunas  5. Análise detalhada  6. Inicialização
   ============================================================================= */

/* ------------------------ 1. CONFIGURAÇÃO E FORMATAÇÃO ------------------------ */

// Publicado na Vercel (ou aberto como arquivo local), usa a API de produção;
// servido pelo próprio Flask, usa a mesma origem
const API_PRODUCAO = 'https://jmpinvestimentos.onrender.com';
const API = (location.origin === API_PRODUCAO || location.port === '5000') ? '' : API_PRODUCAO;

// Liquidez mínima de R$ 500 mil; os indicadores começam sem limite
const FILTROS_PADRAO = {
    liq_min: '500000', pl_max: '', pvp_max: '', divida_max: '', roe_min: '',
    roic_min: '', margem_min: '', cagr_min: '', dy_min: '',
};
const METODO_PADRAO = 'graham';
const ITENS_POR_PAGINA = 25;
const CHAVE_CACHE = 'jmp:buscas:v4';   // últimas respostas por método e filtros
const CHAVE_PREFERENCIAS = 'jmp:preferencias:v1';

let dados = [];
let pagina = 1;
let feriados = {};   // data (AAAA-MM-DD) -> nome do feriado, vindo da BrasilAPI
let ultimaRequisicao = 0;

const $ = id => document.getElementById(id);
const icones = () => window.lucide && lucide.createIcons();
const ehNumero = v => typeof v === 'number' && Number.isFinite(v);
const escapar = t => String(t ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const dataBr = d => d.split('-').reverse().join('/');   // AAAA-MM-DD -> DD/MM/AAAA

// Formatação brasileira (1.234,56); dado ausente aparece como "N/D"
const formato = casas => new Intl.NumberFormat('pt-BR', {
    minimumFractionDigits: casas, maximumFractionDigits: casas,
});
const num = (v, casas = 2, sufixo = '') => ehNumero(v) ? formato(casas).format(v) + sufixo : 'N/D';
const pct = (v, casas = 1) => ehNumero(v) ? `${formato(casas).format(v * 100)}%` : 'N/D';
const comSinal = (v, casas = 1) => (v > 0 ? '+' : '') + pct(v, casas);
const reais = v => ehNumero(v) ? `R$ ${formato(2).format(v)}` : 'N/D';
const grande = v => {   // valores grandes: R$ 1,2 bi / R$ 350,0 mi
    if (!ehNumero(v)) return 'N/D';
    const abs = Math.abs(v);
    const [divisor, sufixo] = abs >= 1e9 ? [1e9, 'bi'] : abs >= 1e6 ? [1e6, 'mi'] : [1e3, 'mil'];
    return `R$ ${formato(1).format(v / divisor)} ${sufixo}`;
};
const cor = v => !ehNumero(v) ? '' : v < 0 ? 'baixa' : 'alta';   // sem dado: sem cor

// Logotipo da empresa; se a imagem falhar, usa as iniciais do código
const logoOuIniciais = (url, ticker) => {
    // Só letras e números: o endereço vai dentro do onerror, onde aspas quebrariam o código
    const letras = String(ticker ?? '').replace(/[^A-Za-z0-9]/g, '').slice(0, 2);
    const iniciais = `https://ui-avatars.com/api/?name=${letras}` +
        '&background=1e293f&color=16c784&bold=true';
    return `<img src="${escapar(url)}" alt="" loading="lazy"
        onerror="this.onerror=null;this.src='${iniciais}'">`;
};

// Preferências e cache guardados no navegador (sem armazenamento disponível, segue sem eles)
const lerArmazenado = chave => {
    try { return JSON.parse(localStorage.getItem(chave)); } catch { return null; }
};
const gravarArmazenado = (chave, valor) => {
    try { localStorage.setItem(chave, JSON.stringify(valor)); return true; } catch { return false; }
};


/* ----------------------------- 2. BALÃO DE AJUDA ----------------------------- */

// Um só elemento para todos os itens com data-tip, posicionado a cada uso para ficar inteiro
// na tela e sem cobrir o item explicado. Abre com o mouse, o teclado (Tab) e o toque.
let balao;
const esconderBalao = () => { if (balao) balao.hidden = true; };

function mostrarBalao(alvo) {
    if (!alvo.dataset.tip) return esconderBalao();
    balao.textContent = alvo.dataset.tip;
    alvo.setAttribute('aria-describedby', 'balao');   // o leitor de tela lê o balão com o item
    Object.assign(balao.style, { left: '0px', top: '0px' });
    balao.hidden = false;
    const item = alvo.getBoundingClientRect();
    const caixa = balao.getBoundingClientRect();
    const margem = 8;
    const cabeAbaixo = item.bottom + margem + caixa.height <= window.innerHeight;
    const topo = cabeAbaixo
        ? item.bottom + margem
        : Math.max(margem, item.top - margem - caixa.height);
    const centro = item.left + item.width / 2 - caixa.width / 2;
    const esquerda = Math.min(Math.max(margem, centro), window.innerWidth - caixa.width - margem);
    Object.assign(balao.style, { left: `${esquerda}px`, top: `${topo}px` });
}

function iniciarBaloes() {
    balao = Object.assign(document.createElement('div'), { id: 'balao', hidden: true });
    balao.setAttribute('role', 'tooltip');
    document.body.append(balao);
    const alvoDe = evento => evento.target.closest?.('[data-tip]');
    const alternar = evento => {
        const alvo = alvoDe(evento);
        alvo ? mostrarBalao(alvo) : esconderBalao();
    };
    document.addEventListener('mouseover', e => {
        const alvo = alvoDe(e);
        if (alvo) mostrarBalao(alvo);
    });
    document.addEventListener('mouseout', e => {
        const alvo = alvoDe(e);
        if (alvo && !alvo.contains(e.relatedTarget)) esconderBalao();
    });
    document.addEventListener('focusin', alternar);
    document.addEventListener('focusout', esconderBalao);
    document.addEventListener('click', alternar);   // toque no celular
    window.addEventListener('scroll', esconderBalao, true);
}


/* ------------------------------ 3. STATUS DA B3 ------------------------------ */

// Dias sem pregão na B3 que não são feriados nacionais (não vêm da BrasilAPI)
const SEM_PREGAO = { '12-24': 'Véspera de Natal', '12-31': 'Último dia do ano' };

// Data, dia da semana e minutos do dia no horário de Brasília
function horaB3() {
    const partes = new Intl.DateTimeFormat('en-US', {
        timeZone: 'America/Sao_Paulo', weekday: 'short', year: 'numeric', month: '2-digit',
        day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
    }).formatToParts(new Date());
    const p = Object.fromEntries(partes.map(x => [x.type, x.value]));
    // Com hour12: false, a meia-noite pode vir como "24"
    return {
        data: `${p.year}-${p.month}-${p.day}`,
        semana: p.weekday,
        minutos: (+p.hour % 24) * 60 + +p.minute,
    };
}

function atualizarRelogio() {
    const agora = new Date();
    const fuso = { timeZone: 'America/Sao_Paulo' };
    $('relogio').textContent =
        `${agora.toLocaleTimeString('pt-BR', fuso)} - ${agora.toLocaleDateString('pt-BR', fuso)}`;
}

function atualizarMercado() {
    const { data, semana, minutos } = horaB3();
    // A B3 segue o horário de verão dos EUA: pregão até 17h com Nova York em horário de verão,
    // senão até 18h
    const nyVerao = new Intl.DateTimeFormat('en-US', {
        timeZone: 'America/New_York', timeZoneName: 'short',
    }).format(new Date()).includes('EDT');
    const fechamento = nyVerao ? 17 : 18;
    const horario = `O pregão regular da B3 vai das 10h às ${fechamento}h (horário de Brasília), ` +
        'de segunda a sexta-feira.';
    const feriado = feriados[data] || SEM_PREGAO[data.slice(5)];
    let texto = 'B3 Fechada';
    let motivo = `Fora do horário de negociação. ${horario}`;
    let aberto = false;

    if (['Sat', 'Sun'].includes(semana)) {
        motivo = `Fim de semana: não há pregão aos sábados e domingos. ${horario}`;
    } else if (feriado) {
        motivo = `Feriado (${feriado}): a B3 não abre neste dia.`;
    } else if (minutos >= 600 && minutos < fechamento * 60) {   // das 10h ao fechamento
        aberto = true;
        texto = 'B3 Aberta';
        motivo = `Pregão em andamento até as ${fechamento}h. ` +
            'Os indicadores têm atraso de até 15 minutos.';
    } else if (minutos >= 585 && minutos < 600) {   // pré-abertura: das 9h45 às 10h
        texto = 'B3 Pré-abertura';
        motivo = 'Pré-abertura: as ofertas já são registradas, mas os negócios começam às 10h.';
    }

    $('status-mercado').className = `mercado ${aberto ? 'aberto' : 'fechado'}`;
    $('status-mercado').dataset.tip = motivo;
    $('texto-mercado').textContent = texto;
}

async function carregarFeriados() {
    try {
        const ano = horaB3().data.slice(0, 4);
        const resposta = await fetch(`https://brasilapi.com.br/api/feriados/v1/${ano}`);
        if (!resposta.ok) return;
        const lista = await resposta.json();
        feriados = Object.fromEntries(lista.map(f => [f.date, f.name]));
    } catch { /* sem feriados: considera apenas fins de semana */ }
}


/* ----------------------- 4. RANKING, FILTROS E COLUNAS ----------------------- */

// Indicadores que podem ser exibidos ou ocultados pelo botão "Colunas"
const coluna = (id, titulo, valor, dica, padrao = true) => ({ id, titulo, valor, dica, padrao });
const COLUNAS_OPCIONAIS = [
    coluna('preco', 'Cotação', i => reais(i.preco),
        'Último preço negociado (atraso de até 15 min)'),
    coluna('pl', 'P/L', i => num(i.pl, 1),
        'Preço ÷ lucro por ação dos últimos 12 meses. Menor = mais barata'),
    coluna('pvp', 'P/VP', i => num(i.pvp, 2),
        'Preço ÷ valor patrimonial por ação. Abaixo de 1, custa menos que o patrimônio'),
    coluna('roic', 'ROIC', i => pct(i.roic),
        'Lucro operacional ÷ capital investido. Maior = negócio mais eficiente'),
    coluna('roe', 'ROE', i => pct(i.roe),
        'Lucro ÷ patrimônio dos acionistas. Maior = melhor'),
    coluna('dy', 'DY', i => pct(i.dy),
        'Dividendos dos últimos 12 meses sobre o preço'),
    coluna('cresc', 'Cresc. 5a', i => pct(i.crescimento),
        'Crescimento anual do lucro por ação em 5 anos'),
    coluna('ebit_ev', 'EBIT/EV', i => pct(i.ebit_ev),
        'Lucro operacional ÷ valor da empresa. Maior = mais barata', false),
    coluna('margem', 'Margem', i => pct(i.margem),
        'Parcela da receita que vira lucro', false),
    coluna('divida', 'Dív./PL', i => num(i.divida_patrimonio, 2),
        'Dívida bruta ÷ patrimônio líquido. Menor = menos endividada', false),
    coluna('liquidez', 'Liquidez', i => grande(i.liquidez),
        'Volume médio negociado por dia (30 pregões)', false),
];
const colunasPadrao = () => COLUNAS_OPCIONAIS.filter(c => c.padrao).map(c => c.id);

const preferencias = { colunas: null, ...lerArmazenado(CHAVE_PREFERENCIAS) };
preferencias.colunas ||= colunasPadrao();
const salvarPreferencias = () => gravarArmazenado(CHAVE_PREFERENCIAS, preferencias);

// Cada método: o balão do botão (fórmula, o que busca, regra e ordem do ranking)
// e as duas colunas da tabela, com a fórmula no balão do título. Os valores vêm calculados
// pelo servidor (estrategias.py) com os indicadores da API: a plataforma não recalcula indicadores.
const resultado = (titulo, valor, dica, classe = () => '') => ({ titulo, valor, dica, classe });
const METODOS = {
    graham: {
        balao: {
            formula: 'Preço Justo = √(22,5 × LPA médio de 3 anos × VPA)',
            busca: 'ações abaixo do preço justo.', ordem: 'maior margem de segurança.',
            regra: 'lucro médio de 3 anos e patrimônio positivos.',
        },
        colunas: [
            resultado('Preço Justo Graham', i => reais(i.valor_justo),
                '√(22,5 × LPA médio de 3 anos × VPA): maior preço com (preço ÷ LPA médio de 3 anos) × P/VP até 22,5'),
            resultado('Margem de Segurança', i => pct(i.potencial),
                'Preço justo ÷ cotação − 1: quanto o preço justo está acima da cotação',
                i => cor(i.potencial)),
        ],
    },
    bazin: {
        balao: {
            formula: 'Preço Teto = dividendos por ação de 12 meses ÷ 6%',
            busca: 'renda com dividendos.', ordem: 'maior desconto em relação ao teto.',
            regra: 'Dividend Yield de pelo menos 6%.',
        },
        colunas: [
            resultado('Preço Teto Bazin', i => reais(i.preco_teto),
                'Dividendos por ação de 12 meses ÷ 6%: preço máximo para render 6% ao ano'),
            resultado('Desconto ao Teto', i => pct(i.potencial),
                'Preço teto ÷ cotação − 1: quanto o preço teto está acima da cotação',
                i => cor(i.potencial)),
        ],
    },
    greenblatt: {
        balao: {
            formula: 'Pontuação = posição em ROIC + posição em EBIT/EV',
            busca: 'empresas boas e baratas.', ordem: 'menor pontuação.',
            regra: 'exclui bancos, seguradoras e utilidade pública.',
        },
        colunas: [
            resultado('Pontuação', i => `${num(i.potencial, 0)} pts`,
                'Posição em ROIC + posição em EBIT/EV: menor = melhor'),
            resultado('Posições ROIC + EBIT/EV',
                i => `${num(i.pos_roic, 0)}º + ${num(i.pos_ebit_ev, 0)}º`,
                'Posição no ranking de ROIC + posição no de EBIT/EV'),
        ],
    },
    lynch: {
        balao: {
            formula: 'PEG = P/L ÷ crescimento anual do lucro (%)',
            busca: 'crescimento a preço razoável.', ordem: 'menor PEG (abaixo de 1 é barato).',
            regra: 'lucro e crescimento positivos.',
        },
        colunas: [
            resultado('PEG Ratio', i => num(i.peg_ratio, 4),
                'P/L ÷ crescimento anual do lucro (%): abaixo de 1 é barato'),
            resultado('Crescimento (CAGR)', i => `${pct(i.crescimento)} a.a.`,
                'Crescimento anual do lucro por ação em 5 anos', i => cor(i.crescimento)),
        ],
    },
};

// Destaca o botão escolhido de um grupo e informa o estado aos leitores de tela
// (aria-selected nas abas, aria-checked nos grupos de opções)
function marcarBotao(seletor, campo, valor, atributoAria) {
    document.querySelectorAll(seletor).forEach(b => {
        const ativo = b.dataset[campo] === valor;
        b.classList.toggle('ativa', ativo);
        b.setAttribute(atributoAria, ativo);
    });
}

function mudarAba(aba) {
    marcarBotao('.botao-aba', 'aba', aba, 'aria-selected');
    $('aba-ranking').classList.toggle('ativa', aba === 'ranking');
    $('aba-detalhes').classList.toggle('ativa', aba === 'detalhes');
    if (aba === 'detalhes' && !$('lista-tickers').children.length) carregarTickers();
}

function marcarEstrategia(metodo) {
    marcarBotao('.estrategia', 'metodo', metodo, 'aria-checked');
    $('metodo').value = metodo;
    montarCabecalho();
}

// Acrescenta a cada botão de estratégia o balão com a explicação do método
function montarExplicacoesMetodos() {
    document.querySelectorAll('.estrategia').forEach(botao => {
        botao.setAttribute('role', 'radio');   // o grupo é um radiogroup: aria-checked vale para radio
        const { formula, busca, regra, ordem } = METODOS[botao.dataset.metodo].balao;
        botao.insertAdjacentHTML('beforeend', `<span class="explicacao-metodo" role="tooltip">
            <b>${formula}</b> <span><em>Busca:</em> ${busca}</span>
            <span><em>Regra:</em> ${regra}</span> <span><em>Ranking:</em> ${ordem}</span></span>`);
    });
}

function selecionarEstrategia(metodo) {
    marcarEstrategia(metodo);
    carregarDados();
}

const colunasVisiveis = () => COLUNAS_OPCIONAIS.filter(c => preferencias.colunas.includes(c.id));

// Colunas da tabela: a cotação (se marcada), as duas do método (sempre) e as demais marcadas
function colunasDaTabela() {
    const visiveis = colunasVisiveis();
    return {
        preco: visiveis.find(c => c.id === 'preco'),
        doMetodo: METODOS[$('metodo').value].colunas,
        outras: visiveis.filter(c => c.id !== 'preco'),
    };
}

function montarCabecalho() {
    const { preco, doMetodo, outras } = colunasDaTabela();
    const th = (c, classe = '') =>
        `<th class="${classe}" data-tip="${escapar(c.dica)}" tabindex="0">${c.titulo}</th>`;
    $('cabecalho-tabela').innerHTML = '<th>#</th><th class="esq">Empresa</th>' +
        (preco ? th(preco) : '') + doMetodo.map(c => th(c, 'coluna-metodo')).join('') +
        outras.map(c => th(c)).join('');
}

function montarMenuColunas() {
    const opcao = c => {
        const marcada = preferencias.colunas.includes(c.id) ? 'checked' : '';
        return `<label><input type="checkbox" value="${c.id}" ${marcada}
            onchange="alternarColuna(this)"> ${c.titulo}</label>`;
    };
    $('lista-colunas').innerHTML = '<p>Exibir colunas</p>' + COLUNAS_OPCIONAIS.map(opcao).join('') +
        '<button class="link" onclick="restaurarColunas()">' +
        '<i data-lucide="rotate-ccw"></i> Colunas padrão</button>';
    icones();
}

function alternarMenuColunas(evento) {
    evento.stopPropagation();
    const abrir = $('lista-colunas').hidden;
    $('lista-colunas').hidden = !abrir;
    $('botao-colunas').setAttribute('aria-expanded', abrir);
}

function aplicarColunas(colunas) {
    preferencias.colunas = colunas;
    salvarPreferencias();
    montarCabecalho();
    renderizarTabela();
}

// Marca ou desmarca uma coluna mantendo a ordem de COLUNAS_OPCIONAIS
function alternarColuna(caixa) {
    aplicarColunas(COLUNAS_OPCIONAIS.map(c => c.id)
        .filter(id => id === caixa.value ? caixa.checked : preferencias.colunas.includes(id)));
}

function restaurarColunas() {
    aplicarColunas(colunasPadrao());
    montarMenuColunas();
}

// Mostra no título dos filtros quantos estão diferentes do padrão
function atualizarSeloFiltros() {
    const alterados = Object.entries(FILTROS_PADRAO).filter(([c, v]) => $(c).value !== v).length;
    $('selo-filtros').hidden = alterados === 0;
    $('selo-filtros').textContent = `${alterados} alterado${alterados > 1 ? 's' : ''}`;
}

function preencherFiltros(filtros) {
    for (const campo of Object.keys(FILTROS_PADRAO)) {
        $(campo).value = filtros[campo] ?? FILTROS_PADRAO[campo];
    }
}

function restaurarPadrao() {
    preencherFiltros(FILTROS_PADRAO);
    carregarDados();
}

function limparDataReferencia() {
    $('data_ref').value = '';
    carregarDados();
}

function lerTela() {
    const filtros = { metodo: $('metodo').value, data: $('data_ref').value };
    for (const campo of Object.keys(FILTROS_PADRAO)) filtros[campo] = $(campo).value;
    return filtros;
}

function status(texto, tipo = '') {
    $('status-dados').className = `status ${tipo}`;
    $('status-dados').textContent = texto;
}

function descreverData(dataBase, historico) {
    if (!dataBase) return '';
    if (historico) return `Modo de teste: dados do pregão de ${dataBr(dataBase)}`;
    const data = new Date(dataBase);
    const hora = data.toLocaleTimeString('pt-BR', { hour: '2-digit', minute: '2-digit' });
    return `Última atualização: ${data.toLocaleDateString('pt-BR')} às ${hora}`;
}

function mensagemTabela(titulo, texto = '', carregando = false) {
    const colunas = colunasVisiveis().length + 4;   // #, empresa e as duas colunas do método
    const carregador = carregando ? '<div class="carregador"></div>' : '';
    $('tabela-resultados').tBodies[0].innerHTML = `<tr><td colspan="${colunas}" class="mensagem">
        ${carregador}<h3>${escapar(titulo)}</h3><p>${escapar(texto)}</p></td></tr>`;
}

// Cache das últimas buscas: { filtros: últimos filtros usados, buscas: { chave: resposta } }
const lerCache = () => ({ filtros: null, buscas: {}, ...lerArmazenado(CHAVE_CACHE) });
const chaveBusca = filtros => JSON.stringify(filtros);

function guardarBusca(filtros, lista, dataBase) {
    const cache = lerCache();
    cache.filtros = filtros;
    cache.buscas[chaveBusca(filtros)] = { dados: lista, dataBase, quando: Date.now() };
    // Mantém só as 10 buscas mais recentes; se o navegador recusar por falta de espaço,
    // descarta as mais antigas até caber (os últimos filtros usados ficam sempre)
    const recentes = (a, b) => cache.buscas[b].quando - cache.buscas[a].quando;
    const chaves = Object.keys(cache.buscas).sort(recentes);
    for (let manter = Math.min(chaves.length, 10); manter >= 0; manter--) {
        chaves.slice(manter).forEach(c => delete cache.buscas[c]);
        if (gravarArmazenado(CHAVE_CACHE, cache)) return;
    }
}

/**
 * Consulta o ranking com resposta imediata: se esta mesma busca (método + filtros) já foi
 * feita, mostra na hora o último resultado e atualiza em segundo plano. Na primeira visita,
 * o servidor responde com a última coleta gravada no banco.
 * forcar = true (ícone de atualizar) pede ao servidor uma coleta nova antes de responder.
 */
async function carregarDados(forcar = false) {
    atualizarSeloFiltros();
    const filtros = lerTela();
    const historico = !!filtros.data;
    const anterior = lerCache().buscas[chaveBusca(filtros)];
    const id = ++ultimaRequisicao;
    $('botao-atualizar').classList.add('girando');

    let avisoLento;
    if (anterior) {
        exibir(anterior.dados);
        status(`${descreverData(anterior.dataBase, historico)} · atualizando...`, 'carregando');
    } else {
        mensagemTabela('Consultando...', '', true);
        status('Consultando...', 'carregando');
        // O servidor gratuito pode estar reiniciando: explica a espera em vez de parecer travado
        avisoLento = setTimeout(() => {
            if (id !== ultimaRequisicao) return;
            mensagemTabela('O servidor está iniciando',
                'A primeira consulta pode levar até 1 minuto. As próximas são imediatas.', true);
        }, 4000);
    }

    try {
        const parametros = forcar && !historico ? { ...filtros, atualizar: '1' } : filtros;
        const resposta = await fetch(`${API}/api/rankings?${new URLSearchParams(parametros)}`);
        const corpo = await resposta.json().catch(() => null);
        if (id !== ultimaRequisicao) return;   // o usuário já mudou o filtro
        if (!resposta.ok || !Array.isArray(corpo)) {
            throw new Error(corpo?.erro || `Erro ${resposta.status} no servidor.`);
        }
        // Momento da coleta; com data de referência, o pregão usado
        const dataBase = resposta.headers.get('X-Data-Base') || '';
        exibir(corpo);
        status(descreverData(dataBase, historico));
        guardarBusca(filtros, corpo, dataBase);
    } catch (erro) {
        if (id !== ultimaRequisicao) return;
        const semConexao = erro instanceof TypeError;   // falha de rede (ex.: servidor acordando)
        const texto = semConexao
            ? 'Servidor iniciando. Tente novamente em alguns segundos.'
            : erro.message;
        // Com a mesma busca já guardada, ela fica na tela com o aviso (ex.: servidor acordando
        // ou liquidez do ano anterior em cálculo); sem ela, o erro é mostrado na tabela
        if (anterior) return status(`${texto} Exibindo a última busca.`, 'erro');
        exibir([], false);
        $('info-paginacao').textContent = '0 ações';
        $('pagina-atual').textContent = '1';
        status(texto, 'erro');
        mensagemTabela(historico ? 'Sem dados para a data de referência'
            : 'Não foi possível carregar o ranking', texto);
    } finally {
        clearTimeout(avisoLento);
        if (id === ultimaRequisicao) $('botao-atualizar').classList.remove('girando');
    }
}

function exibir(lista, renderizar = true) {
    dados = lista;
    pagina = 1;
    $('contagem-acoes').textContent = dados.length;
    if (renderizar) renderizarTabela();
}

function renderizarTabela() {
    if (!dados.length) {
        mensagemTabela('Nenhuma ação atende aos filtros',
            'Afrouxe algum filtro ou use "Restaurar padrão".');
        $('info-paginacao').textContent = '0 ações';
        $('pagina-atual').textContent = '1';
        return;
    }
    const { preco, doMetodo, outras } = colunasDaTabela();
    const inicio = (pagina - 1) * ITENS_POR_PAGINA;
    const fim = Math.min(inicio + ITENS_POR_PAGINA, dados.length);

    // Cada célula é um link para a análise: o clique abre em nova aba e o botão direito
    // oferece "Abrir em nova aba/janela". Só a célula da empresa entra na navegação por teclado.
    $('tabela-resultados').tBodies[0].innerHTML = dados.slice(inicio, fim).map(item => {
        const url = linkAnalise(item.ticker);
        const celula = (conteudo, classe = '', foco = false) =>
            `<td class="${classe}"><a class="celula-link" href="${url}" target="_blank"
                rel="noopener" ${foco ? '' : 'tabindex="-1"'}>${conteudo}</a></td>`;
        const empresa = `<div class="empresa">${logoOuIniciais(item.logo, item.ticker)}
            <div><strong>${escapar(item.ticker)}</strong>
            <small>${escapar(item.nome)}</small></div></div>`;
        const metodo = doMetodo.map((c, i) =>
            celula(c.valor(item), `coluna-metodo ${i === 0 ? 'destaque' : ''} ${c.classe(item)}`));
        return `<tr title="Abrir a análise de ${escapar(item.ticker)} em nova aba">
            ${celula(`<span class="posicao">${item.rank}º</span>`)}
            ${celula(empresa, 'esq', true)}
            ${preco ? celula(preco.valor(item)) : ''}
            ${metodo.join('')}
            ${outras.map(c => celula(c.valor(item))).join('')}
        </tr>`;
    }).join('');

    $('info-paginacao').textContent = `${inicio + 1}–${fim} de ${dados.length} ações`;
    $('pagina-atual').textContent = `${pagina} de ${Math.ceil(dados.length / ITENS_POR_PAGINA)}`;
}

function mudarPagina(direcao) {
    const total = Math.max(1, Math.ceil(dados.length / ITENS_POR_PAGINA));
    pagina = Math.min(Math.max(pagina + direcao, 1), total);
    renderizarTabela();
}

// Limita o campo de data ao período do histórico e informa esse período ao usuário
async function configurarDataReferencia() {
    const campo = $('data_ref');
    campo.max = horaB3().data;
    try {
        const { inicio, fim } = await (await fetch(`${API}/api/historico/periodo`)).json();
        if (inicio) {
            campo.min = inicio;   // depois do último dia coletado, vale o último pregão disponível
            $('periodo-historico').textContent =
                `Histórico disponível de ${dataBr(inicio)} a ${dataBr(fim)}.`;
        } else {
            $('periodo-historico').textContent = 'Histórico ainda vazio: as coletas diárias ' +
                'começam a ser gravadas após a implantação.';
        }
    } catch { /* sem informação do período: o servidor também valida a data */ }
}


/* --------------------------- 5. ANÁLISE DETALHADA ---------------------------- */

const SETORES = {
    'Commercial Services': 'Serviços Comerciais', 'Communications': 'Comunicações',
    'Consumer Durables': 'Bens Duráveis', 'Consumer Non-Durables': 'Bens Não Duráveis',
    'Consumer Services': 'Serviços ao Consumidor', 'Distribution Services': 'Distribuição',
    'Electronic Technology': 'Tecnologia Eletrônica', 'Energy Minerals': 'Petróleo e Gás',
    'Finance': 'Financeiro e Imobiliário', 'Health Services': 'Serviços de Saúde',
    'Health Technology': 'Tecnologia em Saúde', 'Industrial Services': 'Serviços Industriais',
    'Miscellaneous': 'Diversos', 'Non-Energy Minerals': 'Mineração e Siderurgia',
    'Process Industries': 'Indústrias de Processo', 'Producer Manufacturing': 'Bens Industriais',
    'Retail Trade': 'Varejo', 'Technology Services': 'Tecnologia', 'Transportation': 'Transporte',
    'Utilities': 'Utilidade Pública',
};

// Explicação de cada indicador (ícone "?" na tela de análise)
const EXPLICA = {
    pl: 'Preço da ação ÷ lucro por ação dos últimos 12 meses. Mostra quantos anos de lucro ' +
        'equivalem ao preço. Quanto menor, mais barata.',
    pvp: 'Preço da ação ÷ patrimônio por ação. Abaixo de 1, a ação custa menos que o patrimônio ' +
        'da empresa. Quanto menor, mais barata.',
    ebit_ev: 'Lucro operacional ÷ valor da empresa (ações + dívidas − caixa): o rendimento ' +
        'operacional usado por Greenblatt. Quanto maior, mais barata.',
    lpa: 'Lucro dos últimos 12 meses dividido pelo número de ações: quanto do lucro cabe a ' +
        'cada ação.',
    lpa_medio_3a: 'Média do lucro por ação dos três últimos exercícios anuais. É o lucro usado ' +
        'por Graham no cálculo do preço justo.',
    vpa: 'Patrimônio dividido pelo número de ações: quanto do patrimônio cabe a cada ação.',
    roe: 'Lucro ÷ patrimônio: quanto a empresa lucra com o dinheiro dos sócios. ' +
        'Quanto maior, melhor.',
    roic: 'Lucro operacional ÷ capital investido (dos sócios e de dívidas): mede a eficiência ' +
        'do negócio. Quanto maior, melhor.',
    margem: 'De cada R$ 100 que a empresa vende, quanto vira lucro. Quanto maior, melhor.',
    crescimento: 'Quanto o lucro por ação cresceu, em média, por ano nos últimos 5 anos.',
    dy: 'Dividendos pagos nos últimos 12 meses ÷ preço atual: o rendimento em dinheiro que a ' +
        'ação pagou.',
    patrimonio: 'O que a empresa tem (bens e direitos) menos o que deve: o valor que pertence ' +
        'aos sócios.',
    divida_total: 'Total de empréstimos e financiamentos, de curto e de longo prazo.',
    divida_patrimonio: 'Dívida ÷ patrimônio. Acima de 1, a empresa deve mais do que o ' +
        'patrimônio. Quanto menor, mais segura.',
    liquidez: 'Valor médio negociado por dia nos últimos 30 pregões. Com liquidez baixa, é ' +
        'difícil comprar e vender a ação.',
    dpa_12m: 'Dividendos pagos por ação nos últimos 12 meses, em reais.',
};
const info = texto =>
    `<button type="button" class="info" data-tip="${escapar(texto)}" aria-label="Ajuda">?</button>`;

// Leitura da comparação com o setor, por indicador: [melhor, pior]
const LEITURA = {
    pl: ['mais barata', 'mais cara'], pvp: ['mais barata', 'mais cara'],
    ebit_ev: ['mais barata', 'mais cara'],
    divida_patrimonio: ['menos endividada', 'mais endividada'],
    dy: ['paga mais dividendos', 'paga menos dividendos'],
};

// Cores dos gráficos (as mesmas do style.css)
const CORES = {
    alta: '#16c784', baixa: '#ea3943', neutra: '#5b6b88', grade: '#222c40',
    laranja: '#f59e0b', azul: '#60a5fa', roxo: '#a78bfa', cinza: '#cbd5e1',
};
// Aparência comum dos gráficos do Plotly: tema escuro e números no padrão brasileiro
const temaGrafico = (fundo = 'rgba(0,0,0,0)') => ({
    separators: ',.', paper_bgcolor: fundo, plot_bgcolor: fundo,
    font: { color: '#8a96ab', family: 'Inter' },
});

// Em 5 e 10 anos, o gráfico de preços usa candles semanais
const ehSemanal = periodo => ['5 Anos', '10 Anos'].includes(periodo);

async function carregarTickers() {
    try {
        const tickers = await (await fetch(`${API}/api/tickers`)).json();
        $('lista-tickers').innerHTML = tickers.map(t => `<option value="${escapar(t)}">`).join('');
    } catch { /* a busca continua funcionando digitando o código */ }
}

// Endereço da análise de uma ação (abre direto nela: index.html?acao=PETR4)
const linkAnalise = ticker => `?acao=${encodeURIComponent(ticker)}`;

function abrirAnalise(ticker) {
    $('campo-ticker').value = ticker;
    mudarAba('detalhes');
    carregarAnalise();
    window.scrollTo({ top: 0, behavior: 'smooth' });
}

function selecionarPeriodo(periodo) {
    marcarBotao('.periodo', 'periodo', periodo, 'aria-checked');
    $('periodo-grafico').value = periodo;
    carregarAnalise();
}

// Variação do último pregão, a partir dos dois últimos fechamentos diários do gráfico
function variacaoDoDia(grafico, periodo) {
    if (!grafico || ehSemanal(periodo) || grafico.close.length < 2) return '';
    const [anterior, atual] = grafico.close.slice(-2);
    const variacao = atual / anterior - 1;
    const texto = `${comSinal(variacao, 2)} no último pregão`;
    return `<span class="variacao ${cor(variacao)}">${texto}</span>`;
}

function montarCabecalhoAcao(d, periodo) {
    const f = d.fundamentos;
    const setor = SETORES[d.setor] || d.setor || 'Setor não informado';
    const variacao = variacaoDoDia(d.grafico, periodo);
    const link = (url, icone, texto) => `<a class="botao-secundario" href="${escapar(url)}"
        target="_blank" rel="noopener"><i data-lucide="${icone}"></i> ${texto}</a>`;
    return `
    <div class="cartao ficha">
        <div class="ficha-topo">
            <div class="empresa">${logoOuIniciais(d.logo, d.ticker)}
                <div><h2>${escapar(d.nome)}</h2>
                    <div class="etiquetas"><span class="etiqueta">${escapar(d.ticker)}</span>
                    <span class="etiqueta">${escapar(setor)}</span></div></div></div>
            <div class="preco-atual">
                <span class="dica">Cotação</span><strong>${reais(f.preco)}</strong>${variacao}
            </div>
        </div>
        <div class="links">
            ${link(f.links.site_ri, 'building-2', 'Relações com Investidores')}
            ${link(f.links.tradingview, 'external-link', 'Ver no TradingView')}
        </div>
    </div>`;
}

// Preço justo de Graham e preço teto de Bazin (mesmas fórmulas do back-end);
// null quando não se aplicam
const valorJusto = f =>
    f.lpa_medio_3a > 0 && f.vpa > 0 ? Math.sqrt(22.5 * f.lpa_medio_3a * f.vpa) : null;
const precoTeto = f => f.dpa_12m > 0 ? f.dpa_12m / 0.06 : null;

// O que cada estratégia conclui sobre a ação (mesmas fórmulas do back-end, aplicadas aos
// dados atuais)
function montarLeituraMetodos(d) {
    const f = d.fundamentos;
    const mercado = d.comparativo?.indicadores || {};
    const selo = (texto, tipo = '') => `<span class="selo-metodo ${tipo}">${texto}</span>`;
    const caixa = (titulo, ajuda, seloHtml, valor, rotulo, texto) => `<div class="metodo-acao">
        <h4><span>${titulo} ${info(ajuda)}</span>${seloHtml}</h4>
        <span class="valor-grande">${valor}</span>
        <span class="rotulo-valor">${rotulo}</span>
        <p>${texto}</p></div>`;
    const fora = (titulo, ajuda, motivo) =>
        caixa(titulo, ajuda, selo('Fora do método'), 'N/A', 'não se aplica', motivo);

    const justo = valorJusto(f);
    const margem = justo ? justo / f.preco - 1 : null;
    const abaixo = margem > 0;
    const ajudaGraham = 'Preço justo = √(22,5 × LPA médio dos 3 últimos anos × VPA). ' +
        'Se a cotação está abaixo dele, a margem de segurança é positiva.';
    const graham = justo
        ? caixa('Graham', ajudaGraham,
            abaixo ? selo('Abaixo do preço justo', 'positivo')
                : selo('Acima do preço justo', 'negativo'),
            reais(justo), 'preço justo',
            `A cotação (${reais(f.preco)}) está ${abaixo ? 'abaixo' : 'acima'} do preço justo: ` +
            `margem de segurança de <b class="${cor(margem)}">${pct(margem)}</b>.`)
        : fora('Graham', ajudaGraham, ehNumero(f.lpa_medio_3a)
            ? 'O método exige lucro médio de 3 anos e patrimônio positivos.'
            : 'O lucro dos três últimos anos não foi informado pela fonte.');

    const teto = precoTeto(f);
    const rendeSeis = f.dy >= 0.06;
    const ajudaBazin = 'Preço teto = dividendos dos últimos 12 meses ÷ 6%: o maior preço que ' +
        'ainda rende 6% ao ano em dividendos.';
    const bazin = teto
        ? caixa('Bazin', ajudaBazin,
            rendeSeis ? selo('DY ≥ 6%', 'positivo') : selo('DY abaixo de 6%', 'negativo'),
            reais(teto), 'preço teto',
            rendeSeis
                ? `Os dividendos de 12 meses renderam ${pct(f.dy)}. O preço teto está ` +
                  `<b class="alta">${pct(teto / f.preco - 1)}</b> acima da cotação.`
                : `Os dividendos de 12 meses renderam ${pct(f.dy)}, abaixo dos 6% exigidos: ` +
                  'a ação fica fora do ranking de Bazin.')
        : fora('Bazin', ajudaBazin, ehNumero(f.dy)
            ? 'Não pagou dividendos nos últimos 12 meses.'
            : 'Os dividendos dos últimos 12 meses não foram informados pela fonte.');

    // Greenblatt compara com a mediana da B3, pois a posição exata só existe no ranking
    const boaRoic = f.roic > (mercado.roic?.mercado ?? Infinity);
    const barataEv = f.ebit_ev > (mercado.ebit_ev?.mercado ?? Infinity);
    const ajudaGreenblatt = 'Ordena as empresas por ROIC (rentabilidade: maior é melhor) e por ' +
        'EBIT/EV (rendimento operacional: maior é mais barata) e soma as duas posições.';
    const seloGreenblatt = boaRoic && barataEv ? selo('Boa e barata', 'positivo')
        : boaRoic || barataEv ? selo('Atende em parte') : selo('Não atende', 'negativo');
    const rentabilidade = boaRoic ? 'acima' : 'abaixo';
    const precoRelativo = barataEv ? 'abaixo' : 'acima';
    const greenblatt = d.excluida_greenblatt
        ? fora('Greenblatt', ajudaGreenblatt,
            'O método exclui bancos, seguradoras e empresas de utilidade pública.')
        : !(f.roic > 0 && f.ebit_ev > 0)
            ? fora('Greenblatt', ajudaGreenblatt, 'ROIC ou EBIT/EV não informado ou não positivo.')
            : caixa('Greenblatt', ajudaGreenblatt, seloGreenblatt,
                `${pct(f.roic)} <small>ROIC</small> · ${pct(f.ebit_ev)} <small>EBIT/EV</small>`,
                'rentabilidade e preço',
                `Rentabilidade ${rentabilidade} e preço ${precoRelativo} da mediana da B3. ` +
                'A posição no ranking aparece na tela de ranking.');

    const peg = f.pl > 0 && f.crescimento > 0 ? f.pl / (f.crescimento * 100) : null;
    const ajudaLynch = 'PEG = P/L ÷ crescimento anual do lucro (em %). Abaixo de 1, o preço é ' +
        'baixo para o ritmo de crescimento.';
    const [seloLynch, leituraPeg] = peg < 1 ? [selo('PEG < 1', 'positivo'), 'baixo']
        : peg <= 2 ? [selo('PEG entre 1 e 2'), 'razoável'] : [selo('PEG > 2', 'negativo'), 'alto'];
    const lynch = peg
        ? caixa('Lynch', ajudaLynch, seloLynch, num(peg, 4), 'PEG',
            `P/L de ${num(f.pl, 1, 'x')} para um lucro que cresceu ${pct(f.crescimento)} ao ano: ` +
            `preço ${leituraPeg} para esse crescimento.`)
        : fora('Lynch', ajudaLynch, ehNumero(f.crescimento)
            ? 'O método exige lucro e crescimento positivos.'
            : 'O crescimento do lucro não foi informado pela fonte.');

    const grafico = justo || teto ? `<div id="grafico-metodos"></div>
        <p class="dica">Cotação atual comparada aos preços calculados por Graham e Bazin.
            Barra verde: o preço calculado está acima da cotação.</p>` : '';
    return `<div class="cartao">
        <div class="cabecalho-cartao"><h3 class="titulo">O que cada método diz sobre a ação</h3>
            <span class="dica">Fórmulas das quatro estratégias aplicadas aos dados atuais,
                sem os filtros da tela de ranking.</span></div>
        <div class="metodos-acao">${graham}${bazin}${greenblatt}${lynch}</div>
        ${grafico}
    </div>`;
}

// Gráfico: cotação x preço justo de Graham x preço teto de Bazin
function desenharGraficoMetodos(f) {
    const barras = [
        ['Cotação atual', f.preco],
        ['Preço justo (Graham)', valorJusto(f)],
        ['Preço teto (Bazin)', precoTeto(f)],
    ].filter(([, valor]) => ehNumero(valor));
    if (!$('grafico-metodos') || barras.length < 2) return;
    Plotly.newPlot('grafico-metodos', [{
        type: 'bar', orientation: 'h',
        y: barras.map(([rotulo]) => rotulo), x: barras.map(([, valor]) => valor),
        text: barras.map(([, valor]) => reais(valor)),
        textposition: 'outside', cliponaxis: false, hoverinfo: 'skip',
        marker: {
            color: barras.map(([, valor], i) =>
                i === 0 ? CORES.neutra : valor >= f.preco ? CORES.alta : CORES.baixa),
        },
    }], {
        ...temaGrafico(), height: 150, margin: { l: 140, r: 70, t: 4, b: 24 }, bargap: 0.35,
        xaxis: { gridcolor: CORES.grade, tickprefix: 'R$ ' }, yaxis: { autorange: 'reversed' },
    }, { displayModeBar: false, responsive: true });
}

// Todos os indicadores da empresa, por grupo, com a mediana do setor e da B3 quando há comparação
function montarIndicadores(d) {
    const f = d.fundamentos;
    const c = d.comparativo || { indicadores: {} };
    const vezes = casas => v => num(v, casas, 'x');
    const crescimento = v => ehNumero(v) ? `${pct(v)} a.a.` : 'N/D';
    const dividendos = v => !ehNumero(f.dy) ? 'N/D' : f.dy > 0 ? reais(v) : 'Sem dividendos';
    // [chave, rótulo, formato, menor é melhor? (ausente = indicador sem comparação)]
    const grupos = [
        ['Preço', [
            ['pl', 'Preço sobre lucro (P/L)', vezes(1), true],
            ['pvp', 'Preço sobre patrimônio (P/VP)', vezes(2), true],
            ['ebit_ev', 'EBIT/EV (rendimento operacional)', pct, false],
            ['lpa', 'Lucro por ação (LPA, 12 meses)', reais],
            ['lpa_medio_3a', 'LPA médio (3 últimos anos)', reais],
            ['vpa', 'Valor patrimonial por ação (VPA)', reais],
        ]],
        ['Rentabilidade e crescimento', [
            ['roe', 'ROE', pct, false],
            ['roic', 'ROIC', pct, false],
            ['margem', 'Margem líquida', pct, false],
            ['crescimento', 'Crescimento do lucro (5 anos)', crescimento],
        ]],
        ['Dividendos', [
            ['dy', 'Dividend Yield (12 meses)', pct, false],
            ['dpa_12m', 'Dividendos por ação (12 meses)', dividendos],
        ]],
        ['Endividamento e liquidez', [
            ['divida_patrimonio', 'Dívida / Patrimônio', vezes(2), true],
            ['divida_total', 'Dívida bruta', grande],
            ['patrimonio', 'Patrimônio líquido', grande],
            ['liquidez', 'Liquidez média diária', grande],
        ]],
    ];

    const linha = ([chave, rotulo, fmt, menorMelhor]) => {
        const valor = f[chave];
        const mediana = menorMelhor === undefined ? null : c.indicadores[chave];
        // Múltiplos de preço negativos ou nulos não permitem dizer se a ação é barata ou cara
        const multiploInvalido = ['pl', 'pvp', 'ebit_ev'].includes(chave) && valor <= 0;
        let leitura = '';
        let classe = '';
        if (mediana && ehNumero(valor) && !multiploInvalido && ehNumero(mediana.setor)) {
            const melhor = menorMelhor ? valor < mediana.setor : valor > mediana.setor;
            const [bom, ruim] = LEITURA[chave] || ['mais rentável', 'menos rentável'];
            const texto = melhor ? bom : ruim;
            classe = melhor ? 'alta' : 'baixa';
            leitura = `${texto[0].toUpperCase()}${texto.slice(1)} que a mediana do setor`;
        }
        const mediaCelula = v => mediana
            ? `<td>${fmt(v)}</td>`
            : '<td class="sem-comparacao">—</td>';
        return `<tr><td><span class="rotulo">${rotulo} ${info(EXPLICA[chave])}</span></td>
            <td class="valor ${classe}">${fmt(valor)}</td>
            ${mediaCelula(mediana?.setor)}${mediaCelula(mediana?.mercado)}
            <td class="leitura-indicador">${leitura}</td></tr>`;
    };

    const corpo = grupos.map(([titulo, itens]) =>
        `<tr class="grupo-linha"><th colspan="5">${titulo}</th></tr>${itens.map(linha).join('')}`
    ).join('');
    return `<div class="cartao">
        <div class="cabecalho-cartao"><h3 class="titulo">Indicadores da empresa</h3>
            <span class="dica">Comparação com a mediana de ${c.empresas_setor ?? 0} empresas do
                setor e de ${c.empresas_mercado ?? 0} da B3 com a liquidez mínima padrão
                (critério do NEFIN), uma classe de ação por empresa. Verde: melhor que o setor;
                vermelho: pior; “—”: sem comparação.</span></div>
        <table class="comparativo"><thead><tr><th>Indicador</th><th>${escapar(d.ticker)}</th>
            <th>Mediana do setor</th><th>Mediana da B3</th>
            <th class="leitura-indicador">Comparação com o setor</th></tr></thead>
        <tbody>${corpo}</tbody></table>
    </div>`;
}

// Evolução dos indicadores registrados a cada pregão no banco
function montarEvolucao(historico) {
    const pontos = (historico || []).length;
    const desde = pontos ? dataBr(historico[0].dia) : '';
    let texto = 'Ainda não há registros desta ação. A plataforma grava um ponto por pregão.';
    if (pontos === 1) {
        texto = `Registrado desde ${desde}. ` +
            'O gráfico aparece a partir do segundo pregão registrado.';
    } else if (pontos > 1) {
        texto = `Um ponto por pregão, desde ${desde}. ` +
            'Passe o mouse sobre um dia para ver todos os valores.';
    }
    const graficos = pontos < 2 ? '' : `<div class="evolucao-graficos">
        <div><h4>Preço: P/L e P/VP (vezes)</h4><div id="evolucao-multiplos"></div></div>
        <div><h4>Rentabilidade e dividendos: ROE e DY (%)</h4>
            <div id="evolucao-percentuais"></div></div></div>`;
    return `<div class="cartao">
        <div class="cabecalho-cartao"><h3 class="titulo">Evolução dos indicadores</h3>
            <span class="dica">${texto}</span></div>
        ${graficos}
    </div>`;
}

// Dois gráficos, cada um na sua escala, para que variações pequenas fiquem visíveis.
// Com até 15 pregões, cada ponto mostra o valor; com mais, só o último, para não poluir.
function desenharEvolucao(historico) {
    if (!$('evolucao-multiplos')) return;
    const datas = historico.map(h => dataBr(h.dia).slice(0, 5));   // DD/MM
    const comValorEmTodos = historico.length <= 15;
    const vezes = v => `${formato(v < 10 ? 2 : 1).format(v)}x`;
    const percentual = v => `${formato(1).format(v)}%`;
    const serie = (nome, campo, corSerie, fmt, fator = 1) => {
        const y = historico.map(h => ehNumero(h[campo]) ? h[campo] * fator : null);
        const comRotulo = i => comValorEmTodos || i === y.length - 1;
        return {
            name: nome, x: datas, y, mode: 'lines+markers+text', cliponaxis: false,
            line: { color: corSerie, width: 2 }, marker: { size: 6 },
            text: y.map((v, i) => v !== null && comRotulo(i) ? fmt(v) : ''),
            textposition: 'top center', textfont: { size: 11, color: corSerie },
            customdata: y.map(v => v === null ? 'N/D' : fmt(v)),
            hovertemplate: `${nome}: %{customdata}<extra></extra>`,
        };
    };
    const layout = {
        ...temaGrafico(), height: 260, margin: { l: 44, r: 16, t: 28, b: 32 },
        hovermode: 'x unified', showlegend: true, legend: { orientation: 'h', y: 1.18, x: 0 },
        xaxis: { gridcolor: CORES.grade, type: 'category' },
        yaxis: { gridcolor: CORES.grade, zeroline: false, automargin: true },
    };
    const opcoes = { displayModeBar: false, responsive: true };
    Plotly.newPlot('evolucao-multiplos', [
        serie('P/L', 'pl', CORES.azul, vezes),
        serie('P/VP', 'pvp', CORES.laranja, vezes),
    ], layout, opcoes);
    Plotly.newPlot('evolucao-percentuais', [
        serie('ROE', 'roe', CORES.roxo, percentual, 100),
        serie('DY', 'dy', CORES.alta, percentual, 100),
    ], { ...layout, yaxis: { ...layout.yaxis, ticksuffix: '%' } }, opcoes);
}

// Resumo do período exibido no gráfico de preços
function resumoPeriodo(g) {
    const fechamentos = g.close.filter(ehNumero);
    if (fechamentos.length < 2) return '';
    const maxima = Math.max(...g.high.filter(ehNumero));
    const minima = Math.min(...g.low.filter(ehNumero));
    const atual = fechamentos.at(-1);
    const variacao = atual / fechamentos[0] - 1;
    const distancia = atual / maxima - 1;
    const volumes = g.volume.filter(ehNumero);
    const volumeMedio = volumes.length ? volumes.reduce((a, b) => a + b, 0) / volumes.length : null;
    const ibov = (g.ibov || []).filter(ehNumero);
    const variacaoIbov = ibov.length > 1 ? ibov.at(-1) / ibov[0] - 1 : null;
    const temIbov = ehNumero(variacaoIbov);
    const relativo = temIbov ? (1 + variacao) / (1 + variacaoIbov) - 1 : null;
    const compacto = new Intl.NumberFormat('pt-BR', {
        notation: 'compact', maximumFractionDigits: 1,
    });
    const item = (rotulo, valor, dica, classe = '') => `<div data-tip="${dica}" tabindex="0">` +
        `<span>${rotulo}</span><strong class="${classe}">${valor}</strong></div>`;
    return [
        item('Variação no período', comSinal(variacao),
            'Do primeiro ao último fechamento exibido', cor(variacao)),
        item('Ibovespa no período', temIbov ? comSinal(variacaoIbov) : 'N/D',
            'Variação do índice no mesmo período', cor(variacaoIbov)),
        item('Máxima', reais(maxima), 'Maior preço negociado no período'),
        item('Mínima', reais(minima), 'Menor preço negociado no período'),
        item('Distância da máxima', pct(distancia),
            'Quanto a cotação atual está abaixo da máxima do período', cor(distancia)),
        item('Ação x Ibovespa', temIbov ? comSinal(relativo) : 'N/D',
            'Quanto a ação foi melhor (+) ou pior (−) que o Ibovespa no período', cor(relativo)),
        item('Volume médio',
            ehNumero(volumeMedio) ? `${compacto.format(volumeMedio)} ações` : 'N/D',
            'Média de ações negociadas por candle no período'),
    ].join('');
}

function desenharGrafico(g, periodo) {
    const semanal = ehSemanal(periodo);
    const subiu = g.close.map((c, i) => c >= g.open[i]);
    // Linhas de 70 (sobrecompra) e 30 (sobrevenda) no painel do IFR
    const linhaRef = (y, corLinha) => ({
        x: [g.datas[0], g.datas.at(-1)], y: [y, y], yaxis: 'y3', mode: 'lines',
        line: { color: corLinha, width: 1, dash: 'dot' }, hoverinfo: 'skip', showlegend: false,
    });
    const series = [
        {
            type: 'candlestick', name: 'Preço', x: g.datas,
            open: g.open, high: g.high, low: g.low, close: g.close,
            increasing: { line: { color: CORES.alta } },
            decreasing: { line: { color: CORES.baixa } },
        },
        {
            name: semanal ? 'Média 10 sem.' : 'Média 50', x: g.datas, y: g.media_curta,
            mode: 'lines', line: { color: CORES.laranja, width: 1.5 },
        },
        {
            name: semanal ? 'Média 40 sem.' : 'Média 200', x: g.datas, y: g.media_longa,
            mode: 'lines', line: { color: CORES.azul, width: 1.5 },
        },
        {
            type: 'bar', name: 'Volume', x: g.datas, y: g.volume, yaxis: 'y2', showlegend: false,
            marker: { color: subiu.map(s => s ? 'rgba(22,199,132,.25)' : 'rgba(234,57,67,.25)') },
        },
        {
            name: 'IFR (14)', x: g.datas, y: g.ifr, yaxis: 'y3', mode: 'lines',
            line: { color: CORES.roxo, width: 1.5 },
        },
        linhaRef(70, CORES.baixa),
        linhaRef(30, CORES.alta),
    ];
    // Ibovespa na mesma base da ação (começa no mesmo preço): mostra quem subiu mais no período
    if (g.ibov_base?.some(ehNumero)) {
        series.push({
            name: 'Ibovespa (mesma base)', x: g.datas, y: g.ibov_base, customdata: g.ibov,
            mode: 'lines', line: { color: CORES.cinza, width: 1.5, dash: 'dot' },
            hovertemplate: 'Ibovespa: %{customdata:,.0f} pts<extra></extra>',
        });
    }
    const eixo = { gridcolor: CORES.grade, zerolinecolor: CORES.grade };
    const layout = {
        ...temaGrafico('#111827'), height: 560, margin: { l: 56, r: 16, t: 8, b: 32 },
        hovermode: 'x unified', legend: { orientation: 'h', y: 1.06 },
        xaxis: { ...eixo, type: 'category', nticks: 8, rangeslider: { visible: false } },
        yaxis: { ...eixo, domain: [0.32, 1], tickprefix: 'R$ ' },
        // Volume sobreposto ao preço, ocupando só os 20% inferiores (escala 5x o maior volume)
        yaxis2: {
            overlaying: 'y', range: [0, Math.max(...g.volume) * 5 || 1],
            showgrid: false, showticklabels: false,
        },
        yaxis3: { ...eixo, domain: [0, 0.24], range: [0, 100], tickvals: [30, 70], title: 'IFR' },
    };
    $('grafico-precos').innerHTML = '';
    Plotly.newPlot('grafico-precos', series, layout, { displaylogo: false, responsive: true });
}

let ultimaAnalise = 0;   // número da última consulta, para descartar respostas atrasadas

// Falha na consulta: mensagem no lugar da ficha e o restante da análise oculto
function mostrarFalhaAnalise(titulo, texto) {
    $('ficha-container').innerHTML =
        `<div class="cartao vazio"><h3>${titulo}</h3><p>${texto}</p></div>`;
    $('secao-grafico').hidden = true;
    for (const id of ['leitura-container', 'indicadores-container', 'evolucao-container']) {
        $(id).innerHTML = '';
    }
}

async function carregarAnalise() {
    const ticker = $('campo-ticker').value.toUpperCase().trim().replace('.SA', '');
    const periodo = $('periodo-grafico').value;
    if (!ticker) return;
    const id = ++ultimaAnalise;
    $('secao-grafico').hidden = false;
    $('grafico-precos').innerHTML = '<div class="mensagem"><div class="carregador"></div></div>';
    if (!$('ficha-container').querySelector('.ficha')) {
        $('ficha-container').innerHTML = '<div class="cartao mensagem">' +
            '<div class="carregador"></div><p>Carregando indicadores...</p></div>';
    }

    try {
        const consulta = new URLSearchParams({ ticker, periodo });
        const d = await (await fetch(`${API}/api/analise?${consulta}`)).json();
        if (id !== ultimaAnalise) return;   // o usuário já pediu outra ação ou outro período
        if (d.erro) return mostrarFalhaAnalise(escapar(d.erro), 'Confira o código digitado.');
        document.title = `${d.ticker} · ${d.nome} | JMP Investimentos`;
        $('ficha-container').innerHTML = montarCabecalhoAcao(d, periodo);
        $('leitura-container').innerHTML = montarLeituraMetodos(d);
        $('indicadores-container').innerHTML = montarIndicadores(d);
        $('evolucao-container').innerHTML = montarEvolucao(d.historico);
        desenharGraficoMetodos(d.fundamentos);
        desenharEvolucao(d.historico);
        if (d.grafico?.datas.length) {
            $('resumo-periodo').innerHTML = resumoPeriodo(d.grafico);
            desenharGrafico(d.grafico, periodo);
        } else {
            $('resumo-periodo').innerHTML = '';
            $('grafico-precos').innerHTML = `<div class="mensagem">
                <p>Não foi possível obter o histórico de preços agora (fonte: Yahoo Finance).</p>
                <button class="botao-secundario" onclick="carregarAnalise()">
                    <i data-lucide="refresh-cw"></i> Tentar novamente</button></div>`;
        }
    } catch {
        if (id !== ultimaAnalise) return;
        mostrarFalhaAnalise('Não foi possível carregar a ação',
            'O servidor pode estar iniciando. <button class="botao-secundario" ' +
            'onclick="carregarAnalise()"><i data-lucide="refresh-cw"></i> ' +
            'Tentar novamente</button>');
    }
    icones();
}


/* ----------------------------- 6. INICIALIZAÇÃO ------------------------------ */

document.addEventListener('DOMContentLoaded', () => {
    iniciarBaloes();
    // Abre no método Graham, com os últimos filtros usados; se essa busca já foi feita,
    // aparece na hora
    const cache = lerCache();
    preencherFiltros(cache.filtros || FILTROS_PADRAO);
    $('data_ref').value = cache.filtros?.data || '';
    if ($('data_ref').value) $('data_ref').closest('details').open = true;
    montarMenuColunas();
    montarExplicacoesMetodos();
    marcarEstrategia(METODO_PADRAO);
    carregarDados();
    // Aberta pelo link de uma ação (nova aba): vai direto para a análise dela
    const acao = new URLSearchParams(location.search).get('acao');
    if (acao) abrirAnalise(acao.toUpperCase());
    configurarDataReferencia();

    // Fecha o menu de colunas ao clicar fora dele ou apertar Esc
    const fecharMenu = () => {
        $('lista-colunas').hidden = true;
        $('botao-colunas').setAttribute('aria-expanded', false);
    };
    document.addEventListener('click', e => {
        if (!e.target.closest('.menu-colunas')) fecharMenu();
    });
    // Esc também fecha o balão de ajuda, sem precisar tirar o mouse ou o foco do item
    document.addEventListener('keydown', e => {
        if (e.key !== 'Escape') return;
        fecharMenu();
        esconderBalao();
    });

    atualizarRelogio();
    setInterval(atualizarRelogio, 1000);
    atualizarMercado();
    setInterval(atualizarMercado, 30000);
    carregarFeriados().then(atualizarMercado);
    icones();
});
