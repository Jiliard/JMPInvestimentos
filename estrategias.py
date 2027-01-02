"""
Filtros e métodos de ranqueamento descritos na monografia.

    Graham      Preço Justo = √(22,5 × LPA médio 3 anos × VPA)
    Bazin       Preço Teto = DPA 12m ÷ 0,06 (só DY ≥ 6%)
    Greenblatt  Posição(ROIC) + Posição(EBIT/EV)
    Lynch       PEG = P/L ÷ crescimento do lucro (%)

Cada método aplica só as regras do seu autor. O único filtro preenchido por padrão é a
liquidez mínima, que segue o critério do NEFIN (FEA-USP): volume diário acima de R$ 500 mil
em mais de 80% dos pregões do ano anterior e listagem antes de dezembro desse ano.
"""

import numpy as np
import pandas as pd

# Mínimos de DY, ROE, ROIC, margem e CAGR em %; liquidez em R$; P/L, P/VP e dívida/patrimônio
# em vezes. None = filtro desligado.
FILTROS_PADRAO = {
    "liq_min": 500_000, "pl_max": None, "pvp_max": None, "roe_min": None, "roic_min": None,
    "margem_min": None, "cagr_min": None, "divida_max": None, "dy_min": None,
}
COLUNAS_LIQUIDEZ = ["volume_80", "listada_antes", "volume_ano"]

# Greenblatt exclui instituições financeiras e utilidade pública (balanços não comparáveis).
# Utilidade pública sai pelo setor; as financeiras, pela indústria, porque no TradingView o
# setor "Finance" também reúne incorporadoras, shoppings e locadoras.
GREENBLATT_SETORES_EXCLUIDOS = {"Utilities"}
GREENBLATT_INDUSTRIAS_EXCLUIDAS = {
    "Major Banks", "Regional Banks", "Savings Banks", "Investment Banks/Brokers",
    "Investment Managers", "Financial Conglomerates", "Financial Publishing/Services",
    "Multi-Line Insurance", "Property/Casualty Insurance", "Life/Health Insurance",
    "Specialty Insurance", "Insurance Brokers/Services",
}


def anexar_liquidez(df, liquidez):
    """
    Junta às ações a negociação do ano anterior. Ação sem registro não passa na liquidez
    mínima: não há como saber se foi negociada no ano anterior.
    """
    df = df.drop(columns=COLUNAS_LIQUIDEZ, errors="ignore")
    tabela = pd.DataFrame(liquidez, columns=["ticker"] + COLUNAS_LIQUIDEZ)
    df = df.merge(tabela, on="ticker", how="left")
    df["listada_antes"] = df["listada_antes"].eq(True)   # sem registro (NaN) vira False
    for coluna in ("volume_80", "volume_ano"):
        df[coluna] = pd.to_numeric(df[coluna], errors="coerce")
    return df


def uma_acao_por_empresa(df):
    """
    Mantém só a classe mais negociada de cada empresa (ex.: PETR4 em vez de PETR3), como no
    NEFIN: a de maior volume no ano anterior; sem esse dado, a de maior liquidez atual.
    As 4 primeiras letras do ticker identificam a empresa na B3.
    """
    volume_ano = df["volume_ano"] if "volume_ano" in df else pd.Series(np.nan, index=df.index)
    ordem = df.assign(_ano=volume_ano.fillna(-1)).sort_values(
        ["_ano", "liquidez", "ticker"],
        ascending=[False, False, True])   # empate: ordem alfabética
    return ordem[~ordem["ticker"].str[:4].duplicated()].drop(columns="_ano")


def aplicar_filtros(df, filtros):
    """
    Filtros do usuário. Valor None (campo vazio) ou máximo 0 desliga o filtro.
    Com o filtro preenchido, a ação sem o indicador sai da lista, pois não há como confirmar
    que cumpre o limite (a API não calcula, por exemplo, o P/L de quem tem prejuízo).
    """
    mantem = pd.Series(True, index=df.index)
    if filtros["liq_min"] is not None:   # NEFIN: volume_80 > liq_min e listada antes de dezembro
        if "volume_80" in df:
            mantem &= (df["volume_80"] > filtros["liq_min"]) & df["listada_antes"]
        else:
            mantem &= False
    if filtros["pl_max"]:    # P/L negativo = prejuízo
        mantem &= df["pl"].between(0, filtros["pl_max"], inclusive="right")
    if filtros["pvp_max"]:   # P/VP negativo = patrimônio negativo
        mantem &= df["pvp"].between(0, filtros["pvp_max"], inclusive="right")
    if filtros["divida_max"]:
        mantem &= (df["patrimonio"] > 0) & (df["divida_patrimonio"] <= filtros["divida_max"])
    for chave, coluna in [("dy_min", "dy"), ("roe_min", "roe"), ("roic_min", "roic"),
                          ("margem_min", "margem"), ("cagr_min", "crescimento")]:
        if filtros[chave] is not None:
            mantem &= df[coluna] >= filtros[chave] / 100
    return df[mantem]


def graham(df):
    """
    Preço justo: o maior preço com P/L sobre o LPA médio de 3 anos × P/VP até 22,5. Exige LPA
    médio e VPA positivos e ordena pela margem de segurança (preço justo ÷ cotação − 1).
    """
    df = df[(df["lpa_medio_3a"] > 0) & (df["vpa"] > 0)].copy()
    df["valor_justo"] = np.sqrt(22.5 * df["lpa_medio_3a"] * df["vpa"])
    df["potencial"] = df["valor_justo"] / df["preco"] - 1   # margem de segurança
    # Empate: ordem alfabética do código
    return df.sort_values(["potencial", "ticker"], ascending=[False, True])


def bazin(df):
    """
    Preço teto = DPA de 12 meses ÷ 0,06, só com DY de pelo menos 6%; maior desconto primeiro.
    """
    df = df[df["dy"] >= 0.06].copy()
    df["preco_teto"] = df["dpa_12m"] / 0.06
    df["potencial"] = df["preco_teto"] / df["preco"] - 1    # desconto frente ao teto
    # Empate: ordem alfabética do código
    return df.sort_values(["potencial", "ticker"], ascending=[False, True])


def excluida_greenblatt(df):
    """Instituições financeiras e utilidade pública; sem setor não dá para garantir a regra."""
    return (df["setor"].isin(GREENBLATT_SETORES_EXCLUIDOS)
            | df["industria"].isin(GREENBLATT_INDUSTRIAS_EXCLUIDAS)
            | df["setor"].isna() | df["industria"].isna())


def rendimento_operacional(df):
    """
    EBIT/EV de Greenblatt; EV zero ou negativo deixa o valor vazio. Coletas antigas não têm
    EBIT e EV separados: nelas vale o inverso do EV/EBIT da mesma fonte (mesma conta).
    """
    vazio = pd.Series(np.nan, index=df.index)
    ebit, ev = df.get("ebit", vazio), df.get("ev", vazio)
    evebit = df.get("evebit", vazio)
    direto = ebit / ev.where(ev > 0)
    antigo = 1 / evebit.where(evebit != 0)
    return direto.where(ebit.notna() & ev.notna(), antigo)


def greenblatt(df):
    """
    Fórmula Mágica: soma das posições em ROIC e em EBIT/EV (1 = maior valor), sem financeiras
    e utilidade pública e só com os dois indicadores positivos; menor soma primeiro.
    """
    df = df.copy()
    df["ebit_ev"] = rendimento_operacional(df)
    df = df[~excluida_greenblatt(df) & (df["ebit_ev"] > 0) & (df["roic"] > 0)].copy()
    df["pos_roic"] = df["roic"].rank(ascending=False, method="min")
    df["pos_ebit_ev"] = df["ebit_ev"].rank(ascending=False, method="min")  # maior = mais barata
    df["potencial"] = df["pos_roic"] + df["pos_ebit_ev"]   # pontuação: menor é melhor
    return df.sort_values(["potencial", "ticker"])         # empate: ordem alfabética


def lynch(df):
    """
    PEG = P/L ÷ crescimento anual do LPA em pontos percentuais, com os dois positivos;
    menor PEG primeiro.
    """
    df = df[(df["pl"] > 0) & (df["crescimento"] > 0)].copy()
    df["peg_ratio"] = df["pl"] / (df["crescimento"] * 100)
    return df.sort_values(["peg_ratio", "ticker"])          # empate: ordem alfabética


METODOS = {"graham": graham, "bazin": bazin, "greenblatt": greenblatt, "lynch": lynch}


def preparar(registros, colunas_numericas):
    """DataFrame pronto para ranquear, a partir do banco (registros) ou da coleta."""
    df = pd.DataFrame(registros, copy=True)   # cópia: não altera o DataFrame que vai ao banco
    for coluna in colunas_numericas:
        df[coluna] = pd.to_numeric(df[coluna], errors="coerce") if coluna in df else np.nan
    df["ebit_ev"] = rendimento_operacional(df)
    return df


def ranquear(df, metodo, filtros):
    """Uma ação por empresa -> filtros -> método -> coluna "rank" (1 = melhor)."""
    df = aplicar_filtros(uma_acao_por_empresa(df), filtros)
    df = METODOS[metodo](df).reset_index(drop=True)
    df["rank"] = df.index + 1
    return df
