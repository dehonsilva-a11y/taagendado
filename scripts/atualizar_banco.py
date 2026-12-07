import os
import re
import sys
import json
import sqlite3
from typing import Any
import pandas as pd

# Adiciona a pasta raiz do projeto ao sys.path para importar o pacote `app`
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from dotenv import load_dotenv
from app.routes.database import (
    LOCAL_DB_PATH,
    ENCRYPTED_DB_PATH,
    inicializar_estrutura_sql,
    criptografar_banco_local,
    gerar_nova_chave
)

CONFIG_MAPEAMENTO_PATH = os.path.join(BASE_DIR, 'config', 'mapeamento_planilha.json')
ENV_PATH = os.path.join(BASE_DIR, '.env')


def garantir_chave_no_env() -> None:
    """Verifica se DB_ENCRYPTION_KEY existe no .env; se não existir, gera e salva automaticamente."""
    load_dotenv(ENV_PATH)
    chave = os.getenv('DB_ENCRYPTION_KEY', '').strip()
    if not chave:
        nova_chave = gerar_nova_chave()
        with open(ENV_PATH, 'a', encoding='utf-8') as f:
            f.write(f"\n# Chave de Criptografia do Banco SQLite para a Vercel\nDB_ENCRYPTION_KEY={nova_chave}\n")
        os.environ['DB_ENCRYPTION_KEY'] = nova_chave
        print("🔐 Nova chave DB_ENCRYPTION_KEY gerada e adicionada ao seu arquivo .env!")
        print("👉 IMPORTANTE: Adicione esta variável na Vercel (Settings -> Environment Variables):")
        print("   Nome: DB_ENCRYPTION_KEY")
        print(f"   Valor: {nova_chave}\n")


def carregar_configuracao_mapeamento() -> dict[str, Any]:
    """Lê o arquivo config/mapeamento_planilha.json com o caminho da planilha e as guias/IDs."""
    if not os.path.exists(CONFIG_MAPEAMENTO_PATH):
        raise FileNotFoundError(
            f"Arquivo de configuração não encontrado: {CONFIG_MAPEAMENTO_PATH}\n"
            "Crie o arquivo informando 'arquivo_planilha' e a lista de 'guias'."
        )
    with open(CONFIG_MAPEAMENTO_PATH, 'r', encoding='utf-8') as f:
        return json.load(f)


def escapar_identificador(nome: str) -> str:
    """Escapa nomes de tabelas ou colunas para uso seguro no SQLite."""
    return '"' + nome.replace('"', '""') + '"'


def garantir_tabela_e_indice_unico(
    conn: sqlite3.Connection,
    nome_tabela: str,
    colunas: list[str],
    coluna_id: str
) -> None:
    """
    Garante que a tabela exista no SQLite, adiciona colunas novas caso a planilha tenha crescido
    e assegura um UNIQUE INDEX na coluna_id para viabilizar o UPSERT nativo (INSERT ... ON CONFLICT).
    """
    cursor = conn.cursor()
    tab_sql = escapar_identificador(nome_tabela)
    id_sql = escapar_identificador(coluna_id)

    cursor.execute(f'PRAGMA table_info({tab_sql})')
    colunas_existentes = [row[1] for row in cursor.fetchall()]

    if not colunas_existentes:
        # Cria a tabela nova com todas as colunas como TEXT e a coluna_id como PRIMARY KEY
        definicoes = []
        for col in colunas:
            col_sql = escapar_identificador(col)
            if col == coluna_id:
                definicoes.append(f'{col_sql} TEXT PRIMARY KEY')
            else:
                definicoes.append(f'{col_sql} TEXT')
        cursor.execute(f'CREATE TABLE {tab_sql} ({", ".join(definicoes)})')
    else:
        # Adiciona colunas novas que apareceram na planilha e ainda não existem na tabela
        for col in colunas:
            if col not in colunas_existentes:
                col_sql = escapar_identificador(col)
                cursor.execute(f'ALTER TABLE {tab_sql} ADD COLUMN {col_sql} TEXT DEFAULT ""')

    # Garante um índice único na coluna_id (necessário se a tabela já existia sem PRIMARY KEY)
    nome_idx_limpo = re.sub(r'[^A-Za-z0-9_]', '_', f'uidx_{nome_tabela}_{coluna_id}')
    idx_sql = escapar_identificador(nome_idx_limpo)
    try:
        cursor.execute(f'CREATE UNIQUE INDEX IF NOT EXISTS {idx_sql} ON {tab_sql} ({id_sql})')
    except sqlite3.IntegrityError:
        # Caso a tabela antiga tivesse IDs duplicados, remove duplicatas mantendo o último registro (maior rowid)
        cursor.execute(
            f'DELETE FROM {tab_sql} WHERE rowid NOT IN '
            f'(SELECT MAX(rowid) FROM {tab_sql} GROUP BY {id_sql})'
        )
        cursor.execute(f'CREATE UNIQUE INDEX IF NOT EXISTS {idx_sql} ON {tab_sql} ({id_sql})')

    conn.commit()


def sincronizar_guia_upsert(
    conn: sqlite3.Connection,
    caminho_planilha: str,
    nome_guia: str,
    nome_tabela: str,
    coluna_id: str
) -> dict[str, int]:
    """
    Lê uma guia do Excel e aplica UPSERT no SQLite com base na coluna_id:
    - ID novo       -> INSERT (adiciona o registro)
    - ID já existe  -> UPDATE (substitui todos os campos pelas novas informações)
    """
    print(f"\n📂 Lendo guia '{nome_guia}' -> tabela SQL '{nome_tabela}' (ID principal: '{coluna_id}')...")
    df = pd.read_excel(caminho_planilha, sheet_name=nome_guia, dtype=str).fillna('')

    # Normaliza espaços extras nos cabeçalhos
    df.columns = [str(c).strip() for c in df.columns]
    colunas = list(df.columns)

    if coluna_id not in colunas:
        raise ValueError(
            f"A coluna de ID principal '{coluna_id}' não foi encontrada na guia '{nome_guia}'.\n"
            f"Colunas disponíveis: {colunas}"
        )

    total_lido = len(df)

    # Limpa espaços do ID principal e descarta linhas totalmente sem ID
    df[coluna_id] = df[coluna_id].astype(str).str.strip()
    df = df[df[coluna_id] != '']
    ignorados_sem_id = total_lido - len(df)

    # Se houver IDs repetidos dentro da própria planilha, mantém a última linha (mais recente)
    antes_dedup = len(df)
    df = df.drop_duplicates(subset=[coluna_id], keep='last')
    duplicados_planilha = antes_dedup - len(df)

    # Garante a estrutura da tabela e o índice único no SQLite
    garantir_tabela_e_indice_unico(conn, nome_tabela, colunas, coluna_id)

    cursor = conn.cursor()
    tab_sql = escapar_identificador(nome_tabela)
    id_sql = escapar_identificador(coluna_id)

    # Verifica quais IDs já existem no banco para gerar o resumo exato (novos vs atualizados)
    cursor.execute(f'SELECT {id_sql} FROM {tab_sql}')
    ids_existentes = {str(r[0]).strip() for r in cursor.fetchall()}

    ids_planilha = set(df[coluna_id].tolist())
    qtd_atualizados = len(ids_planilha.intersection(ids_existentes))
    qtd_novos = len(ids_planilha - ids_existentes)

    # Monta a instrução UPSERT nativa do SQLite
    cols_sql = ', '.join(escapar_identificador(c) for c in colunas)
    placeholders = ', '.join('?' for _ in colunas)
    outras_colunas = [c for c in colunas if c != coluna_id]

    if outras_colunas:
        updates_sql = ', '.join(
            f'{escapar_identificador(c)} = excluded.{escapar_identificador(c)}'
            for c in outras_colunas
        )
        upsert_sql = (
            f'INSERT INTO {tab_sql} ({cols_sql}) VALUES ({placeholders}) '
            f'ON CONFLICT({id_sql}) DO UPDATE SET {updates_sql}'
        )
    else:
        upsert_sql = (
            f'INSERT INTO {tab_sql} ({cols_sql}) VALUES ({placeholders}) '
            f'ON CONFLICT({id_sql}) DO NOTHING'
        )

    registros = [tuple(str(v).strip() for v in row) for row in df.itertuples(index=False, name=None)]

    if registros:
        cursor.executemany(upsert_sql, registros)
        conn.commit()

    print(
        f"✅ Tabela '{nome_tabela}' sincronizada! "
        f"Lidos: {total_lido} | Novos inseridos: {qtd_novos} | "
        f"Existentes atualizados: {qtd_atualizados}"
    )
    if duplicados_planilha > 0:
        print(f"   ℹ️ {duplicados_planilha} linha(s) com '{coluna_id}' repetido na planilha foram consolidadas (mantida a última).")
    if ignorados_sem_id > 0:
        print(f"   ⚠️ {ignorados_sem_id} linha(s) ignorada(s) por estarem com '{coluna_id}' vazio.")

    return {
        'lidos': total_lido,
        'novos': qtd_novos,
        'atualizados': qtd_atualizados,
        'duplicados_planilha': duplicados_planilha,
        'sem_id': ignorados_sem_id
    }


def atualizar_banco_noturno() -> None:
    """
    Rotina principal de atualização:
    1. Garante que a chave DB_ENCRYPTION_KEY exista no .env
    2. Lê config/mapeamento_planilha.json (arquivo Excel + guias + coluna_id principal)
    3. Executa UPSERT (insere novos IDs e substitui IDs já existentes) no SQLite local
    4. Compacta e criptografa o banco gerando data/dados_analiticos.enc pronto para a Vercel
    """
    print("=" * 64)
    print("🚀 INICIANDO SINCRONIZAÇÃO VIA JSON (UPSERT) + CRIPTOGRAFIA")
    print("=" * 64)

    garantir_chave_no_env()
    config = carregar_configuracao_mapeamento()

    arquivo_rel = str(config.get('arquivo_planilha', 'Fonte_Dados.xlsx')).strip()
    caminho_planilha = arquivo_rel if os.path.isabs(arquivo_rel) else os.path.join(BASE_DIR, arquivo_rel)

    if not os.path.exists(caminho_planilha):
        raise FileNotFoundError(f"Planilha fonte não encontrada em: {caminho_planilha}")

    guias_config: list[dict[str, Any]] = config.get('guias', [])
    if not guias_config:
        print("⚠️ Nenhuma guia configurada em config/mapeamento_planilha.json.")
        return

    # Verifica quais guias realmente existem na planilha
    excel_info = pd.ExcelFile(caminho_planilha)
    guias_disponiveis = set(excel_info.sheet_names)
    excel_info.close()

    os.makedirs(os.path.dirname(LOCAL_DB_PATH), exist_ok=True)
    conn = sqlite3.connect(LOCAL_DB_PATH)
    inicializar_estrutura_sql(conn)

    guias_processadas = 0
    for item in guias_config:
        nome_guia = str(item.get('guia', '')).strip()
        nome_tabela = str(item.get('tabela') or nome_guia).strip()
        coluna_id = str(item.get('coluna_id', '')).strip()

        if not nome_guia or not coluna_id:
            print(f"⚠️ Entrada incompleta no JSON ignorada: {item}")
            continue

        if nome_guia not in guias_disponiveis:
            print(f"⚠️ Guia '{nome_guia}' não encontrada em '{os.path.basename(caminho_planilha)}' (pulando).")
            continue

        if not re.match(r'^[A-Za-z0-9_]+$', nome_tabela):
            raise ValueError(f"Nome de tabela SQL inválido no JSON: '{nome_tabela}'. Use apenas letras, números e '_'.")

        sincronizar_guia_upsert(
            conn=conn,
            caminho_planilha=caminho_planilha,
            nome_guia=nome_guia,
            nome_tabela=nome_tabela,
            coluna_id=coluna_id
        )
        guias_processadas += 1

    conn.close()

    if guias_processadas == 0:
        print("\n⚠️ Nenhuma guia foi processada. Verifique os nomes das guias no JSON.")

    print("\n🔒 Compactando e criptografando o banco de dados...")
    enc_path = criptografar_banco_local(LOCAL_DB_PATH, ENCRYPTED_DB_PATH)

    tam_db = os.path.getsize(LOCAL_DB_PATH) / 1024
    tam_enc = os.path.getsize(enc_path) / 1024

    print(f"✅ Arquivo seguro gerado: {enc_path}")
    print(f"📊 Tamanho original (.db): {tam_db:.1f} KB -> Criptografado/Compactado (.enc): {tam_enc:.1f} KB")
    print("=" * 64)
    print("🎉 Sincronização concluída! Agora é só dar git push do 'data/dados_analiticos.enc' para a Vercel.")


if __name__ == '__main__':
    atualizar_banco_noturno()
