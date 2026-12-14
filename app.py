from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_from_directory, session
from werkzeug.utils import secure_filename
from werkzeug.security import check_password_hash
from database import get_db, init_db, migrate_db, atualizar_status_pagamentos
from contrato import ler_texto, extrair_dados
from datetime import date, datetime, timedelta
import calendar
import os
import json
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__)

# Chave secreta persistente (guardada fora do git) para manter a sessao valida entre reinicios
_secret_file = os.path.join(BASE_DIR, '.secret_key')
if os.path.exists(_secret_file):
    with open(_secret_file, 'rb') as _f:
        app.secret_key = _f.read()
else:
    _key = os.urandom(24)
    with open(_secret_file, 'wb') as _f:
        _f.write(_key)
    app.secret_key = _key

# Mantem o usuario logado por 30 dias (nao precisa digitar a senha toda vez)
app.permanent_session_lifetime = timedelta(days=30)

# Credenciais de acesso (senha guardada como hash, nunca em texto puro)
LOGIN_USUARIO = 'Adaiane'
LOGIN_SENHA_HASH = 'scrypt:32768:8:1$aOzHOgjUxeN6j5Nl$88e29ae8e01750acc7bc404210997d45120fd69b65c88907a5fc8cd64efe9ff8c8952253d349f6ed868248305a69ec93d7aa6eb69a5735c535c2f199351602bf'

UPLOAD_FOLDER = os.path.join(BASE_DIR, 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


@app.context_processor
def inject_globals():
    return {'hoje': date.today().isoformat(), 'ano_atual': date.today().year}


# ─── LOGIN ────────────────────────────────────────────────────────────────────

@app.before_request
def exigir_login():
    """Bloqueia todas as paginas para quem nao esta logado."""
    rotas_livres = {'login', 'static'}
    if request.endpoint in rotas_livres:
        return
    if not session.get('logado'):
        return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if session.get('logado'):
        return redirect(url_for('index'))
    if request.method == 'POST':
        usuario = (request.form.get('usuario') or '').strip()
        senha = request.form.get('senha') or ''
        if usuario == LOGIN_USUARIO and check_password_hash(LOGIN_SENHA_HASH, senha):
            session.permanent = True
            session['logado'] = True
            return redirect(url_for('index'))
        return render_template('login.html', erro='Usuário ou senha incorretos.')
    return render_template('login.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


# ─── HELPERS ──────────────────────────────────────────────────────────────────

# Encargos que seguem o padrão "valor total + nº de parcelas + mês de início"
ENCARGOS = ['iptu', 'taxa_lixo', 'gas', 'internet', 'taxa_agua', 'taxa_administracao']
PARCELA_COL = {
    'iptu': 'iptu_parcela',
    'taxa_lixo': 'lixo_parcela',
    'gas': 'gas_parcela',
    'internet': 'internet_parcela',
    'taxa_agua': 'taxa_agua_parcela',
    'taxa_administracao': 'taxa_administracao_parcela',
}


def _lancamentos_extrato(conn, inquilino):
    """Lançamentos do extrato, abrindo com o débito anterior e baixando os abatimentos."""
    lancamentos = [dict(l) for l in conn.execute(
        'SELECT * FROM extrato_lancamentos WHERE inquilino_id=?', (inquilino['id'],)
    )]
    abatimentos = conn.execute(
        'SELECT * FROM pagamentos WHERE inquilino_id=? AND abatimento_saldo_anterior > 0',
        (inquilino['id'],)
    ).fetchall()
    for p in abatimentos:
        ano, mes = p['mes_referencia'].split('-')
        lancamentos.append({
            'id': None, 'debito': 0, 'credito': p['abatimento_saldo_anterior'],
            'data': p['data_pagamento'] or p['data_vencimento'] or '',
            'descricao': f'Abatimento do débito anterior (ref {mes}/{ano})',
        })
    lancamentos.sort(key=lambda l: l['data'])

    # saldo_anterior já vem descontado dos abatimentos, por isso são somados de volta
    original = (inquilino['saldo_anterior'] or 0) + sum(p['abatimento_saldo_anterior'] for p in abatimentos)
    if original > 0:
        obs = inquilino['saldo_anterior_obs']
        lancamentos.insert(0, {
            'id': None, 'data': '', 'debito': original, 'credito': 0,
            'descricao': 'Débito anterior' + (f' ({obs})' if obs else ''),
        })
    return lancamentos


def _calc_linhas_extrato(lancamentos):
    """Calcula saldo acumulado e agrupa visualmente por mês (para zebrar linhas do mesmo mês)."""
    linhas = []
    saldo = 0
    grupo = 0
    mes_anterior = None
    for l in lancamentos:
        saldo += (l['debito'] or 0) - (l['credito'] or 0)
        mes = l['data'][:7] if l['data'] else ''
        if mes != mes_anterior:
            grupo += 1
            mes_anterior = mes
        linhas.append({**dict(l), 'saldo_acumulado': saldo, 'grupo': grupo})
    return linhas, saldo


def _ajustar_saldo_anterior(conn, inquilino_id, delta):
    """Ajusta o saldo_anterior do inquilino. delta positivo aumenta (reverte abatimento),
    delta negativo diminui (aplica abatimento). Nunca deixa ficar negativo."""
    if not inquilino_id or not delta:
        return
    inq = conn.execute('SELECT saldo_anterior FROM inquilinos WHERE id=?', (inquilino_id,)).fetchone()
    if not inq:
        return
    novo = max(0, (inq['saldo_anterior'] or 0) + delta)
    conn.execute('UPDATE inquilinos SET saldo_anterior=? WHERE id=?', (novo, inquilino_id))


def _get_parcela(valor_total, n_parcelas, mes_inicio, mes_atual):
    """Retorna (valor_parcela, num, total) se mes_atual é mês de parcela, senão None."""
    if not valor_total or valor_total <= 0:
        return None
    n = n_parcelas or 12
    mi = mes_inicio or 1
    offset = (mes_atual - mi) % 12
    if offset < n:
        return (round(valor_total / n, 2), offset + 1, n)
    return None


def _encargo_cols():
    """Nomes das colunas (valor, parcelas, mês) de todos os encargos, para inquilinos."""
    cols = []
    for e in ENCARGOS:
        cols += [e, f'{e}_n_parcelas', f'{e}_mes']
    return cols


def _encargo_form_values():
    """Lê do formulário os valores de cada encargo, na mesma ordem de _encargo_cols()."""
    vals = []
    for e in ENCARGOS:
        vals.append(float(request.form.get(e) or 0))
        vals.append(int(request.form.get(f'{e}_n_parcelas') or 12))
        vals.append(int(request.form.get(f'{e}_mes') or 1))
    return vals


# ─── HELPER PINTURA ───────────────────────────────────────────────────────────

def _criar_pintura_payments(conn, inq_id, taxa_pintura, data_inicio, data_fim, pintura_forma='entrada_saida'):
    """Mantém as cobranças de pintura de acordo com o cadastro; as já pagas não mudam."""
    total = taxa_pintura or 0
    atuais = {p['observacao']: p for p in conn.execute(
        "SELECT * FROM pagamentos WHERE inquilino_id=? AND observacao IN ('pintura-inicio','pintura-fim')",
        (inq_id,)
    )}
    esperado = {}
    if total > 0 and pintura_forma == 'entrada_saida':
        esperado = {'pintura-inicio': (data_inicio, round(total / 2, 2)),
                    'pintura-fim': (data_fim, round(total / 2, 2))}
    elif total > 0 and pintura_forma == 'saida':
        entrada = atuais.get('pintura-inicio')
        ja_pago = entrada['taxa_pintura'] if entrada and entrada['status'] == 'pago' else 0
        esperado = {'pintura-fim': (data_fim, round(total - ja_pago, 2))}

    hoje = date.today().isoformat()
    for obs in ('pintura-inicio', 'pintura-fim'):
        atual = atuais.get(obs)
        if atual and atual['status'] == 'pago':
            continue
        data, valor = esperado.get(obs, (None, 0))
        if not data or valor <= 0:
            # Sem data no cadastro, a cobrança existente fica como está
            if atual and obs not in esperado:
                conn.execute('DELETE FROM pagamentos WHERE id=?', (atual['id'],))
            continue
        status = 'atrasado' if data < hoje else 'pendente'
        if atual:
            conn.execute(
                'UPDATE pagamentos SET mes_referencia=?, taxa_pintura=?, total=?, valor_liquido=?, '
                'data_vencimento=?, status=? WHERE id=?',
                (data[:7], valor, valor, valor, data, status, atual['id']))
        else:
            conn.execute(
                'INSERT INTO pagamentos (inquilino_id, mes_referencia, taxa_pintura, total, '
                'data_vencimento, status, observacao) VALUES (?,?,?,?,?,?,?)',
                (inq_id, data[:7], valor, valor, data, status, obs))


def _data_vencimento(mes_ref, dia, mes_vencido):
    """Vencimento do mês de referência; quem paga o mês vencido vence no mês seguinte."""
    ano, mes = map(int, mes_ref.split('-'))
    if mes_vencido:
        ano, mes = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    return date(ano, mes, min(dia or 5, calendar.monthrange(ano, mes)[1])).isoformat()


def _salvar_contrato(inq_id):
    file = request.files.get('contrato_arquivo')
    if file and file.filename:
        ext = os.path.splitext(file.filename)[1]
        filename = secure_filename(f"contrato_{inq_id}{ext}")
        file.save(os.path.join(UPLOAD_FOLDER, filename))
        return filename
    return None


# ─── DASHBOARD ────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    atualizar_status_pagamentos()
    conn = get_db()
    total_imoveis = conn.execute("SELECT COUNT(*) FROM imoveis").fetchone()[0]
    total_inquilinos = conn.execute("SELECT COUNT(*) FROM inquilinos WHERE ativo=1").fetchone()[0]
    pendentes = conn.execute(
        "SELECT COUNT(*) FROM pagamentos WHERE status IN ('pendente','atrasado')"
    ).fetchone()[0]
    valor_pendente = conn.execute(
        "SELECT COALESCE(SUM(total),0) FROM pagamentos WHERE status IN ('pendente','atrasado')"
    ).fetchone()[0]

    hoje = date.today()
    em_7_dias = (hoje + timedelta(days=7)).isoformat()

    alertas = conn.execute('''
        SELECT p.*, i.nome, im.endereco
        FROM pagamentos p
        JOIN inquilinos i ON p.inquilino_id = i.id
        JOIN imoveis im ON i.imovel_id = im.id
        WHERE p.status = 'pendente' AND p.data_vencimento <= ?
        ORDER BY p.data_vencimento
    ''', (em_7_dias,)).fetchall()

    atrasados = conn.execute('''
        SELECT p.*, i.nome, im.endereco
        FROM pagamentos p
        JOIN inquilinos i ON p.inquilino_id = i.id
        JOIN imoveis im ON i.imovel_id = im.id
        WHERE p.status = 'atrasado'
        ORDER BY p.data_vencimento
    ''').fetchall()

    ultimos_pagos = conn.execute('''
        SELECT p.*, i.nome
        FROM pagamentos p
        JOIN inquilinos i ON p.inquilino_id = i.id
        WHERE p.status = 'pago'
        ORDER BY p.data_pagamento DESC
        LIMIT 5
    ''').fetchall()

    em_60_dias = (hoje + timedelta(days=60)).isoformat()
    contratos_vencendo = conn.execute('''
        SELECT i.*, im.endereco
        FROM inquilinos i
        LEFT JOIN imoveis im ON i.imovel_id = im.id
        WHERE i.ativo = 1 AND i.data_fim IS NOT NULL AND i.data_fim != ''
              AND i.data_fim <= ?
        ORDER BY i.data_fim
    ''', (em_60_dias,)).fetchall()

    saldos_anteriores = conn.execute('''
        SELECT i.*, im.endereco
        FROM inquilinos i
        LEFT JOIN imoveis im ON i.imovel_id = im.id
        WHERE i.saldo_anterior > 0
        ORDER BY i.saldo_anterior DESC
    ''').fetchall()

    conn.close()
    return render_template('index.html',
        total_imoveis=total_imoveis,
        total_inquilinos=total_inquilinos,
        pendentes=pendentes,
        valor_pendente=valor_pendente,
        alertas=alertas,
        atrasados=atrasados,
        ultimos_pagos=ultimos_pagos,
        contratos_vencendo=contratos_vencendo,
        saldos_anteriores=saldos_anteriores
    )


# ─── IMÓVEIS ──────────────────────────────────────────────────────────────────

@app.route('/imoveis')
def imoveis():
    conn = get_db()
    lista = conn.execute('''
        SELECT im.*, COUNT(i.id) as total_inquilinos
        FROM imoveis im
        LEFT JOIN inquilinos i ON im.id = i.imovel_id AND i.ativo = 1
        GROUP BY im.id ORDER BY im.endereco
    ''').fetchall()
    conn.close()
    return render_template('imoveis.html', imoveis=lista)


@app.route('/imoveis/novo', methods=['GET', 'POST'])
def imovel_novo():
    if request.method == 'POST':
        conn = get_db()
        conn.execute(
            'INSERT INTO imoveis (endereco, complemento, bairro, cidade, descricao) VALUES (?,?,?,?,?)',
            (request.form['endereco'], request.form.get('complemento'),
             request.form.get('bairro'), request.form.get('cidade'),
             request.form.get('descricao'))
        )
        conn.commit()
        conn.close()
        flash('Imóvel cadastrado com sucesso!', 'success')
        return redirect(url_for('imoveis'))
    return render_template('imovel_form.html', imovel=None)


@app.route('/imoveis/<int:id>/editar', methods=['GET', 'POST'])
def imovel_editar(id):
    conn = get_db()
    imovel = conn.execute('SELECT * FROM imoveis WHERE id=?', (id,)).fetchone()
    if request.method == 'POST':
        conn.execute(
            'UPDATE imoveis SET endereco=?, complemento=?, bairro=?, cidade=?, descricao=? WHERE id=?',
            (request.form['endereco'], request.form.get('complemento'),
             request.form.get('bairro'), request.form.get('cidade'),
             request.form.get('descricao'), id)
        )
        conn.commit()
        conn.close()
        flash('Imóvel atualizado!', 'success')
        return redirect(url_for('imoveis'))
    conn.close()
    return render_template('imovel_form.html', imovel=imovel)


@app.route('/imoveis/<int:id>/excluir', methods=['POST'])
def imovel_excluir(id):
    conn = get_db()
    conn.execute('UPDATE inquilinos SET imovel_id=NULL WHERE imovel_id=?', (id,))
    conn.execute('DELETE FROM imoveis WHERE id=?', (id,))
    conn.commit()
    conn.close()
    flash('Imóvel excluído.', 'warning')
    return redirect(url_for('imoveis'))


# ─── INQUILINOS ───────────────────────────────────────────────────────────────

@app.route('/inquilinos')
def inquilinos():
    conn = get_db()
    lista = conn.execute('''
        SELECT i.*, im.endereco as imovel_endereco
        FROM inquilinos i
        LEFT JOIN imoveis im ON i.imovel_id = im.id
        ORDER BY i.ativo DESC, i.nome
    ''').fetchall()
    conn.close()
    return render_template('inquilinos.html', inquilinos=lista)


@app.route('/inquilinos/novo', methods=['GET', 'POST'])
def inquilino_novo():
    conn = get_db()
    imoveis = conn.execute('SELECT * FROM imoveis ORDER BY endereco').fetchall()
    if request.method == 'POST':
        data_inicio = request.form.get('data_inicio') or None
        data_fim = request.form.get('data_fim') or None
        taxa_pintura = float(request.form.get('taxa_pintura') or 0)
        pintura_forma = request.form.get('pintura_forma') or 'entrada_saida'

        cols = (['nome', 'cpf', 'telefone', 'email', 'imovel_id', 'data_inicio', 'data_fim',
                  'aluguel', 'taxa_pintura', 'dia_vencimento'] +
                _encargo_cols() +
                ['taxa_administracao_valor_fixo', 'saldo_anterior', 'saldo_anterior_obs',
                 'pintura_forma', 'pintura_n_parcelas', 'pintura_mes_inicio', 'paga_mes_vencido',
                 'data_ultimo_reajuste', 'observacao'])
        vals = ([request.form['nome'], request.form.get('cpf'), request.form.get('telefone'),
                  request.form.get('email'), request.form.get('imovel_id') or None,
                  data_inicio, data_fim,
                  float(request.form.get('aluguel') or 0), taxa_pintura,
                  int(request.form.get('dia_vencimento') or 5)] +
                _encargo_form_values() +
                [float(request.form.get('taxa_administracao_valor_fixo') or 0),
                 float(request.form.get('saldo_anterior') or 0),
                 request.form.get('saldo_anterior_obs'),
                 pintura_forma,
                 int(request.form.get('pintura_n_parcelas') or 1),
                 int(request.form.get('pintura_mes_inicio') or 1),
                 1 if request.form.get('paga_mes_vencido') else 0,
                 data_inicio, request.form.get('observacao')])
        placeholders = ','.join(['?'] * len(cols))
        cursor = conn.execute(
            f"INSERT INTO inquilinos ({','.join(cols)}) VALUES ({placeholders})", vals
        )
        inq_id = cursor.lastrowid
        contrato_arquivo = _salvar_contrato(inq_id)
        if contrato_arquivo:
            conn.execute('UPDATE inquilinos SET contrato_arquivo=? WHERE id=?', (contrato_arquivo, inq_id))
        _criar_pintura_payments(conn, inq_id, taxa_pintura, data_inicio, data_fim, pintura_forma)
        conn.commit()
        conn.close()
        flash('Inquilino cadastrado com sucesso!', 'success')
        return redirect(url_for('inquilinos'))
    conn.close()
    return render_template('inquilino_form.html', inquilino=None, imoveis=imoveis)


@app.route('/inquilinos/<int:id>/editar', methods=['GET', 'POST'])
def inquilino_editar(id):
    conn = get_db()
    inquilino = conn.execute('SELECT * FROM inquilinos WHERE id=?', (id,)).fetchone()
    imoveis = conn.execute('SELECT * FROM imoveis ORDER BY endereco').fetchall()
    if request.method == 'POST':
        data_inicio = request.form.get('data_inicio') or None
        data_fim = request.form.get('data_fim') or None
        taxa_pintura = float(request.form.get('taxa_pintura') or 0)
        pintura_forma = request.form.get('pintura_forma') or 'entrada_saida'
        novo_aluguel = float(request.form.get('aluguel') or 0)
        data_ultimo_reajuste = inquilino['data_ultimo_reajuste'] or data_inicio
        if request.form.get('aplicar_reajuste') == '1':
            data_ultimo_reajuste = date.today().isoformat()

        cols = (['nome', 'cpf', 'telefone', 'email', 'imovel_id', 'data_inicio', 'data_fim',
                  'aluguel', 'taxa_pintura', 'dia_vencimento'] +
                _encargo_cols() +
                ['taxa_administracao_valor_fixo', 'saldo_anterior', 'saldo_anterior_obs',
                 'pintura_forma', 'pintura_n_parcelas', 'pintura_mes_inicio', 'paga_mes_vencido',
                 'data_ultimo_reajuste', 'ativo', 'observacao'])
        vals = ([request.form['nome'], request.form.get('cpf'), request.form.get('telefone'),
                  request.form.get('email'), request.form.get('imovel_id') or None,
                  data_inicio, data_fim, novo_aluguel, taxa_pintura,
                  int(request.form.get('dia_vencimento') or 5)] +
                _encargo_form_values() +
                [float(request.form.get('taxa_administracao_valor_fixo') or 0),
                 float(request.form.get('saldo_anterior') or 0),
                 request.form.get('saldo_anterior_obs'),
                 pintura_forma,
                 int(request.form.get('pintura_n_parcelas') or 1),
                 int(request.form.get('pintura_mes_inicio') or 1),
                 1 if request.form.get('paga_mes_vencido') else 0,
                 data_ultimo_reajuste, 1 if request.form.get('ativo') else 0,
                 request.form.get('observacao')])
        set_clause = ', '.join(f'{c}=?' for c in cols)
        conn.execute(f"UPDATE inquilinos SET {set_clause} WHERE id=?", vals + [id])
        mes_vencido = 1 if request.form.get('paga_mes_vencido') else 0
        if mes_vencido or inquilino['paga_mes_vencido']:
            abertos = conn.execute(
                "SELECT id, mes_referencia FROM pagamentos WHERE inquilino_id=? AND status!='pago' "
                "AND COALESCE(observacao,'') NOT IN ('pintura-inicio','pintura-fim')", (id,)
            ).fetchall()
            for p in abertos:
                venc = _data_vencimento(p['mes_referencia'], int(request.form.get('dia_vencimento') or 5), mes_vencido)
                status = 'atrasado' if venc < date.today().isoformat() else 'pendente'
                conn.execute('UPDATE pagamentos SET data_vencimento=?, status=? WHERE id=?', (venc, status, p['id']))
        contrato_arquivo = _salvar_contrato(id)
        if contrato_arquivo:
            conn.execute('UPDATE inquilinos SET contrato_arquivo=? WHERE id=?', (contrato_arquivo, id))
        _criar_pintura_payments(conn, id, taxa_pintura, data_inicio, data_fim, pintura_forma)
        conn.commit()
        conn.close()
        flash('Inquilino atualizado!', 'success')
        return redirect(url_for('inquilinos'))
    conn.close()
    return render_template('inquilino_form.html', inquilino=inquilino, imoveis=imoveis)


@app.route('/contratos/<filename>')
def contrato_download(filename):
    return send_from_directory(UPLOAD_FOLDER, secure_filename(filename))


@app.route('/inquilinos/<int:id>/excluir', methods=['POST'])
def inquilino_excluir(id):
    conn = get_db()
    conn.execute('DELETE FROM pagamentos WHERE inquilino_id=?', (id,))
    conn.execute('DELETE FROM extrato_lancamentos WHERE inquilino_id=?', (id,))
    conn.execute('DELETE FROM inquilinos WHERE id=?', (id,))
    conn.commit()
    conn.close()
    flash('Inquilino excluído.', 'warning')
    return redirect(url_for('inquilinos'))


# ─── EXTRATO (CONTA CORRENTE) DO INQUILINO ─────────────────────────────────────

@app.route('/inquilinos/<int:id>/extrato', methods=['GET', 'POST'])
def inquilino_extrato(id):
    conn = get_db()
    inquilino = conn.execute(
        'SELECT i.*, im.endereco, im.complemento FROM inquilinos i '
        'LEFT JOIN imoveis im ON i.imovel_id=im.id WHERE i.id=?', (id,)
    ).fetchone()
    if not inquilino:
        flash('Inquilino não encontrado.', 'warning')
        return redirect(url_for('inquilinos'))

    if request.method == 'POST':
        tipo = request.form.get('tipo')
        valor = float(request.form.get('valor') or 0)
        debito = valor if tipo == 'debito' else 0
        credito = valor if tipo == 'credito' else 0
        conn.execute(
            'INSERT INTO extrato_lancamentos (inquilino_id, data, descricao, debito, credito) '
            'VALUES (?,?,?,?,?)',
            (id, request.form.get('data') or date.today().isoformat(),
             request.form['descricao'], debito, credito)
        )
        conn.commit()
        conn.close()
        flash('Lançamento adicionado!', 'success')
        return redirect(url_for('inquilino_extrato', id=id))

    lancamentos = _lancamentos_extrato(conn, inquilino)
    conn.close()

    linhas, saldo = _calc_linhas_extrato(lancamentos)

    return render_template('extrato.html', inquilino=inquilino, linhas=linhas,
                           saldo_final=saldo, hoje=date.today().isoformat())


@app.route('/extrato/<int:id>/excluir', methods=['POST'])
def extrato_lancamento_excluir(id):
    conn = get_db()
    lanc = conn.execute('SELECT inquilino_id FROM extrato_lancamentos WHERE id=?', (id,)).fetchone()
    conn.execute('DELETE FROM extrato_lancamentos WHERE id=?', (id,))
    conn.commit()
    conn.close()
    flash('Lançamento excluído.', 'warning')
    if lanc:
        return redirect(url_for('inquilino_extrato', id=lanc['inquilino_id']))
    return redirect(url_for('inquilinos'))


def _parcelas_acordo_periodo(conn, prefixo):
    """Parcelas de acordo com vencimento ou pagamento no período (prefixo 'YYYY' ou 'YYYY-MM')."""
    return conn.execute('''
        SELECT p.*, a.devedor, a.credor, a.processo
        FROM parcelas_acordo p
        JOIN acordos a ON p.acordo_id = a.id
        WHERE p.vencimento_previsto LIKE ? OR p.data_pagamento LIKE ?
        ORDER BY COALESCE(p.data_pagamento, p.vencimento_previsto), p.id
    ''', (f'{prefixo}%', f'{prefixo}%')).fetchall()


def _fmt_brl(valor):
    return f"{valor:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.')


def _detalhar_composicao_pagamento(p):
    """Monta um texto tipo 'Aluguel R$1.500,00 + IPTU 2/6 R$181,35' com os itens do pagamento."""
    itens = []
    if p['aluguel']:
        itens.append(f"Aluguel R${_fmt_brl(p['aluguel'])}")
    if p['taxa_pintura']:
        parcela = f" {p['pintura_parcela']}" if p['pintura_parcela'] else ''
        itens.append(f"Pintura{parcela} R${_fmt_brl(p['taxa_pintura'])}")
    for campo, parcela_campo, label in [
        ('iptu', 'iptu_parcela', 'IPTU'),
        ('taxa_lixo', 'lixo_parcela', 'Lixo'),
        ('gas', 'gas_parcela', 'Gás'),
        ('internet', 'internet_parcela', 'Internet'),
        ('taxa_agua', 'taxa_agua_parcela', 'Água'),
        ('taxa_administracao', 'taxa_administracao_parcela', 'Administração'),
    ]:
        valor = p[campo] if campo in p.keys() else None
        if valor:
            parcela = p[parcela_campo] if parcela_campo in p.keys() and p[parcela_campo] else ''
            itens.append(f"{label}{' ' + parcela if parcela else ''} R${_fmt_brl(valor)}")
    return ' + '.join(itens)


@app.route('/inquilinos/<int:id>/extrato/importar-pagamentos', methods=['POST'])
def inquilino_extrato_importar_pagamentos(id):
    conn = get_db()
    pagamentos = conn.execute('''
        SELECT p.* FROM pagamentos p
        WHERE p.inquilino_id = ?
          AND NOT EXISTS (SELECT 1 FROM extrato_lancamentos e WHERE e.pagamento_id = p.id)
        ORDER BY p.mes_referencia
    ''', (id,)).fetchall()

    importados = 0
    for p in pagamentos:
        ano, mes = p['mes_referencia'].split('-')
        composicao = _detalhar_composicao_pagamento(p)
        descricao = f"Ref {mes}/{ano}" + (f" ({composicao})" if composicao else '')
        if p['observacao'] == 'pintura-inicio':
            descricao = f"Pintura (entrada) {mes}/{ano}"
        elif p['observacao'] == 'pintura-fim':
            descricao = f"Pintura (saída) {mes}/{ano}"
        data = p['data_pagamento'] if p['status'] == 'pago' and p['data_pagamento'] else (p['data_vencimento'] or date.today().isoformat())
        desconto_admin = p['desconto_administracao'] or 0

        if p['status'] == 'pago' and desconto_admin > 0:
            valor_liquido = p['total'] - desconto_admin
            for desc, deb, cred in [
                (descricao, 0, p['total']),
                ('tx de adm', desconto_admin, 0),
                ('valor do depósito', valor_liquido, 0),
            ]:
                conn.execute(
                    'INSERT INTO extrato_lancamentos (inquilino_id, data, descricao, debito, credito, pagamento_id) '
                    'VALUES (?,?,?,?,?,?)',
                    (id, data, desc, deb, cred, p['id'])
                )
        else:
            credito = p['total'] if p['status'] == 'pago' else 0
            conn.execute(
                'INSERT INTO extrato_lancamentos (inquilino_id, data, descricao, debito, credito, pagamento_id) '
                'VALUES (?,?,?,?,?,?)',
                (id, data, descricao, p['total'], credito, p['id'])
            )
        importados += 1

    conn.commit()
    conn.close()
    if importados:
        flash(f'{importados} pagamento(s) importado(s) para o extrato!', 'success')
    else:
        flash('Nenhum pagamento novo para importar — já estão todos aqui.', 'info')
    return redirect(url_for('inquilino_extrato', id=id))


@app.route('/inquilinos/<int:id>/extrato/imprimir')
def inquilino_extrato_imprimir(id):
    conn = get_db()
    inquilino = conn.execute(
        'SELECT i.*, im.endereco, im.complemento FROM inquilinos i '
        'LEFT JOIN imoveis im ON i.imovel_id=im.id WHERE i.id=?', (id,)
    ).fetchone()
    if not inquilino:
        conn.close()
        flash('Inquilino não encontrado.', 'warning')
        return redirect(url_for('inquilinos'))
    lancamentos = _lancamentos_extrato(conn, inquilino)
    conn.close()

    linhas, saldo = _calc_linhas_extrato(lancamentos)

    return render_template('extrato_print.html', inquilino=inquilino, linhas=linhas,
                           saldo_final=saldo, hoje=date.today().isoformat(),
                           LINHAS_EM_BRANCO=max(25, len(linhas) + 15))


# ─── PAGAMENTOS ───────────────────────────────────────────────────────────────

@app.route('/pagamentos')
def pagamentos():
    atualizar_status_pagamentos()
    filtro_inquilino = request.args.get('inquilino_id', '')
    filtro_mes = request.args.get('mes', '')
    filtro_status = request.args.get('status', '')

    query = '''
        SELECT p.*, i.nome, i.dia_vencimento, im.endereco
        FROM pagamentos p
        JOIN inquilinos i ON p.inquilino_id = i.id
        JOIN imoveis im ON i.imovel_id = im.id
        WHERE 1=1
    '''
    params = []
    if filtro_inquilino:
        query += ' AND p.inquilino_id = ?'
        params.append(filtro_inquilino)
    if filtro_mes:
        query += ' AND p.mes_referencia = ?'
        params.append(filtro_mes)
    if filtro_status == 'aberto':
        query += " AND p.status IN ('pendente','atrasado')"
    elif filtro_status:
        query += ' AND p.status = ?'
        params.append(filtro_status)
    query += '''
        ORDER BY p.mes_referencia DESC, p.data_vencimento DESC
    '''

    conn = get_db()
    lista = conn.execute(query, params).fetchall()
    todos_inquilinos = conn.execute(
        'SELECT id, nome FROM inquilinos WHERE ativo=1 ORDER BY nome'
    ).fetchall()
    conn.close()
    return render_template('pagamentos.html',
        pagamentos=lista,
        inquilinos=todos_inquilinos,
        filtro_inquilino=filtro_inquilino,
        filtro_mes=filtro_mes,
        filtro_status=filtro_status
    )


@app.route('/pagamentos/gerar', methods=['GET', 'POST'])
def pagamento_gerar():
    conn = get_db()
    inquilinos_ativos = conn.execute(
        'SELECT * FROM inquilinos WHERE ativo=1 ORDER BY nome'
    ).fetchall()

    if request.method == 'POST':
        mes_ref = request.form['mes_referencia']
        inquilino_ids = request.form.getlist('inquilino_ids')
        ano, mes = map(int, mes_ref.split('-'))
        gerados = 0
        for iid in inquilino_ids:
            inq = conn.execute('SELECT * FROM inquilinos WHERE id=?', (iid,)).fetchone()
            existe = conn.execute(
                "SELECT id FROM pagamentos WHERE inquilino_id=? AND mes_referencia=? "
                "AND COALESCE(observacao,'') NOT IN ('pintura-inicio','pintura-fim')",
                (iid, mes_ref)
            ).fetchone()
            if not existe and inq:
                data_venc = _data_vencimento(mes_ref, inq['dia_vencimento'], inq['paga_mes_vencido'])

                total = inq['aluguel'] or 0
                pintura_val = 0
                pintura_parcela = None
                if inq['pintura_forma'] == 'parcelado':
                    info_pintura = _get_parcela(
                        inq['taxa_pintura'] or 0, inq['pintura_n_parcelas'] or 1,
                        inq['pintura_mes_inicio'] or 1, mes
                    )
                    if info_pintura:
                        pintura_val = info_pintura[0]
                        pintura_parcela = f"{info_pintura[1]}/{info_pintura[2]}"
                        total += pintura_val

                pag_cols = ['inquilino_id', 'mes_referencia', 'aluguel', 'taxa_pintura',
                            'pintura_parcela', 'data_vencimento']
                pag_vals = [iid, mes_ref, inq['aluguel'] or 0, pintura_val, pintura_parcela, data_venc]
                for e in ENCARGOS:
                    info = _get_parcela(
                        inq[e] or 0, inq[f'{e}_n_parcelas'] or 12, inq[f'{e}_mes'] or 1, mes
                    )
                    val = info[0] if info else 0
                    parcela = f"{info[1]}/{info[2]}" if info else None
                    total += val
                    pag_cols += [e, PARCELA_COL[e]]
                    pag_vals += [val, parcela]

                desconto_admin = inq['taxa_administracao_valor_fixo'] or 0
                valor_liquido = total - desconto_admin

                status = 'atrasado' if data_venc < date.today().isoformat() else 'pendente'
                pag_cols += ['total', 'status', 'valor_liquido', 'desconto_administracao']
                pag_vals += [total, status, valor_liquido, desconto_admin]
                placeholders = ','.join(['?'] * len(pag_cols))
                conn.execute(
                    f"INSERT INTO pagamentos ({','.join(pag_cols)}) VALUES ({placeholders})",
                    pag_vals
                )
                gerados += 1
        conn.commit()
        conn.close()
        flash(f'{gerados} pagamento(s) gerado(s) para {mes_ref}.', 'success')
        return redirect(url_for('pagamentos'))

    conn.close()
    mes_atual = date.today().strftime('%Y-%m')
    return render_template('pagamento_gerar.html',
        inquilinos=inquilinos_ativos, mes_atual=mes_atual)


@app.route('/pagamentos/novo', methods=['GET', 'POST'])
def pagamento_novo():
    conn = get_db()
    inquilinos_ativos = conn.execute(
        'SELECT i.*, im.endereco FROM inquilinos i LEFT JOIN imoveis im ON i.imovel_id=im.id WHERE i.ativo=1 ORDER BY i.nome'
    ).fetchall()
    if request.method == 'POST':
        aluguel = float(request.form.get('aluguel') or 0)
        taxa_pintura = float(request.form.get('taxa_pintura') or 0)
        encargos_vals = {e: float(request.form.get(e) or 0) for e in ENCARGOS}
        total = aluguel + taxa_pintura + sum(encargos_vals.values())
        data_venc = request.form.get('data_vencimento')
        status = 'atrasado' if data_venc and data_venc < date.today().isoformat() else 'pendente'

        desconto_admin = float(request.form.get('desconto_administracao') or 0)
        valor_liquido = total - desconto_admin
        abatimento_saldo = float(request.form.get('abatimento_saldo_anterior') or 0)

        cols = (['inquilino_id', 'mes_referencia', 'aluguel', 'taxa_pintura'] + ENCARGOS +
                ['total', 'valor_liquido', 'desconto_administracao', 'abatimento_saldo_anterior',
                 'data_vencimento', 'status', 'observacao', 'forma_pagamento'])
        vals = ([request.form['inquilino_id'], request.form['mes_referencia'],
                  aluguel, taxa_pintura] + [encargos_vals[e] for e in ENCARGOS] +
                [total, valor_liquido, desconto_admin, abatimento_saldo, data_venc, status,
                 request.form.get('observacao'), request.form.get('forma_pagamento')])
        placeholders = ','.join(['?'] * len(cols))
        conn.execute(f"INSERT INTO pagamentos ({','.join(cols)}) VALUES ({placeholders})", vals)
        if abatimento_saldo:
            _ajustar_saldo_anterior(conn, request.form['inquilino_id'], -abatimento_saldo)
        conn.commit()
        conn.close()
        flash('Pagamento lançado!', 'success')
        return redirect(url_for('pagamentos'))
    conn.close()
    return render_template('pagamento_form.html', pagamento=None,
                           inquilinos=inquilinos_ativos,
                           mes_atual=date.today().strftime('%Y-%m'))


@app.route('/pagamentos/<int:id>/pagar', methods=['POST'])
def pagamento_pagar(id):
    data_pag = request.form.get('data_pagamento') or date.today().isoformat()
    forma_pagamento = request.form.get('forma_pagamento') or None
    conn = get_db()
    conn.execute(
        "UPDATE pagamentos SET status='pago', data_pagamento=?, forma_pagamento=? WHERE id=?",
        (data_pag, forma_pagamento, id)
    )
    conn.commit()
    conn.close()
    flash('Pagamento registrado como PAGO!', 'success')
    return redirect(request.referrer or url_for('pagamentos'))


@app.route('/pagamentos/<int:id>/editar', methods=['GET', 'POST'])
def pagamento_editar(id):
    conn = get_db()
    pagamento = conn.execute('SELECT * FROM pagamentos WHERE id=?', (id,)).fetchone()
    inquilinos_ativos = conn.execute(
        'SELECT i.*, im.endereco FROM inquilinos i LEFT JOIN imoveis im ON i.imovel_id=im.id WHERE i.ativo=1 ORDER BY i.nome'
    ).fetchall()
    if request.method == 'POST':
        aluguel = float(request.form.get('aluguel') or 0)
        taxa_pintura = float(request.form.get('taxa_pintura') or 0)
        encargos_vals = {e: float(request.form.get(e) or 0) for e in ENCARGOS}
        total = aluguel + taxa_pintura + sum(encargos_vals.values())
        data_pag = request.form.get('data_pagamento') or None
        status = request.form.get('status', 'pendente')

        desconto_admin = float(request.form.get('desconto_administracao') or 0)
        valor_liquido = total - desconto_admin
        abatimento_saldo = float(request.form.get('abatimento_saldo_anterior') or 0)
        abatimento_anterior = pagamento['abatimento_saldo_anterior'] or 0

        cols = (['inquilino_id', 'mes_referencia', 'aluguel', 'taxa_pintura'] + ENCARGOS +
                ['total', 'valor_liquido', 'desconto_administracao', 'abatimento_saldo_anterior',
                 'data_vencimento', 'data_pagamento', 'status', 'observacao', 'forma_pagamento'])
        vals = ([request.form['inquilino_id'], request.form['mes_referencia'],
                  aluguel, taxa_pintura] + [encargos_vals[e] for e in ENCARGOS] +
                [total, valor_liquido, desconto_admin, abatimento_saldo,
                 request.form.get('data_vencimento'), data_pag, status,
                 request.form.get('observacao'), request.form.get('forma_pagamento')])
        set_clause = ', '.join(f'{c}=?' for c in cols)
        conn.execute(f"UPDATE pagamentos SET {set_clause} WHERE id=?", vals + [id])
        if abatimento_anterior:
            _ajustar_saldo_anterior(conn, pagamento['inquilino_id'], abatimento_anterior)
        if abatimento_saldo:
            _ajustar_saldo_anterior(conn, request.form['inquilino_id'], -abatimento_saldo)
        conn.commit()
        conn.close()
        flash('Pagamento atualizado!', 'success')
        return redirect(url_for('pagamentos'))
    conn.close()
    return render_template('pagamento_form.html', pagamento=pagamento,
                           inquilinos=inquilinos_ativos,
                           mes_atual=date.today().strftime('%Y-%m'))


@app.route('/pagamentos/<int:id>/excluir', methods=['POST'])
def pagamento_excluir(id):
    conn = get_db()
    pag = conn.execute(
        'SELECT inquilino_id, abatimento_saldo_anterior FROM pagamentos WHERE id=?', (id,)
    ).fetchone()
    if pag and pag['abatimento_saldo_anterior']:
        _ajustar_saldo_anterior(conn, pag['inquilino_id'], pag['abatimento_saldo_anterior'])
    conn.execute('DELETE FROM pagamentos WHERE id=?', (id,))
    conn.commit()
    conn.close()
    flash('Pagamento excluído.', 'warning')
    return redirect(url_for('pagamentos'))


# ─── ACORDOS JUDICIAIS ─────────────────────────────────────────────────────────

def _calc_parcela_acordo(valor_base, juros, inpc, honorarios_pct):
    total = round((valor_base or 0) + (juros or 0) + (inpc or 0), 2)
    honorarios = round(total * (honorarios_pct or 0) / 100, 2)
    liquido = round(total - honorarios, 2)
    return total, honorarios, liquido


@app.route('/acordos')
def acordos():
    conn = get_db()
    lista = conn.execute('''
        SELECT a.*,
               COUNT(p.id) as qtd_parcelas,
               COALESCE(SUM(CASE WHEN p.situacao='PAGO' THEN p.liquido_credor ELSE 0 END), 0) as liquido_recebido,
               COALESCE(SUM(CASE WHEN p.situacao!='PAGO' THEN p.total_corrigido ELSE 0 END), 0) as total_aberto
        FROM acordos a
        LEFT JOIN parcelas_acordo p ON p.acordo_id = a.id
        GROUP BY a.id
        ORDER BY a.ativo DESC, a.devedor
    ''').fetchall()
    conn.close()
    return render_template('acordos.html', acordos=lista)


@app.route('/acordos/novo', methods=['GET', 'POST'])
def acordo_novo():
    if request.method == 'POST':
        conn = get_db()
        conn.execute('''
            INSERT INTO acordos (processo, credor, devedor, advogado, honorarios_pct, observacao)
            VALUES (?,?,?,?,?,?)
        ''', (
            request.form.get('processo'), request.form['credor'], request.form['devedor'],
            request.form.get('advogado'), float(request.form.get('honorarios_pct') or 0),
            request.form.get('observacao')
        ))
        conn.commit()
        conn.close()
        flash('Acordo cadastrado com sucesso!', 'success')
        return redirect(url_for('acordos'))
    return render_template('acordo_form.html', acordo=None)


@app.route('/acordos/<int:id>/editar', methods=['GET', 'POST'])
def acordo_editar(id):
    conn = get_db()
    acordo = conn.execute('SELECT * FROM acordos WHERE id=?', (id,)).fetchone()
    if request.method == 'POST':
        conn.execute('''
            UPDATE acordos SET processo=?, credor=?, devedor=?, advogado=?,
            honorarios_pct=?, ativo=?, observacao=? WHERE id=?
        ''', (
            request.form.get('processo'), request.form['credor'], request.form['devedor'],
            request.form.get('advogado'), float(request.form.get('honorarios_pct') or 0),
            1 if request.form.get('ativo') else 0, request.form.get('observacao'), id
        ))
        conn.commit()
        conn.close()
        flash('Acordo atualizado!', 'success')
        return redirect(url_for('acordos'))
    conn.close()
    return render_template('acordo_form.html', acordo=acordo)


@app.route('/acordos/<int:id>/excluir', methods=['POST'])
def acordo_excluir(id):
    conn = get_db()
    conn.execute('DELETE FROM parcelas_acordo WHERE acordo_id=?', (id,))
    conn.execute('DELETE FROM acordos WHERE id=?', (id,))
    conn.commit()
    conn.close()
    flash('Acordo excluído.', 'warning')
    return redirect(url_for('acordos'))


@app.route('/acordos/<int:id>')
def acordo_detalhe(id):
    conn = get_db()
    acordo = conn.execute('SELECT * FROM acordos WHERE id=?', (id,)).fetchone()
    parcelas = conn.execute(
        'SELECT * FROM parcelas_acordo WHERE acordo_id=? ORDER BY vencimento_previsto, id',
        (id,)
    ).fetchall()
    conn.close()
    return render_template('acordo_detalhe.html', acordo=acordo, parcelas=parcelas)


@app.route('/acordos/<int:id>/parcelas/nova', methods=['GET', 'POST'])
def parcela_acordo_nova(id):
    conn = get_db()
    acordo = conn.execute('SELECT * FROM acordos WHERE id=?', (id,)).fetchone()
    if request.method == 'POST':
        valor_base = float(request.form.get('valor_base') or 0)
        juros = float(request.form.get('juros') or 0)
        inpc = float(request.form.get('inpc') or 0)
        total, honorarios, liquido = _calc_parcela_acordo(
            valor_base, juros, inpc, acordo['honorarios_pct']
        )
        situacao = request.form.get('situacao', 'ABERTO')
        conn.execute('''
            INSERT INTO parcelas_acordo
            (acordo_id, descricao, vencimento_previsto, data_pagamento, valor_base,
             juros, inpc, total_corrigido, honorarios, liquido_credor, situacao,
             forma_pagamento, observacao)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        ''', (
            id, request.form['descricao'], request.form.get('vencimento_previsto'),
            request.form.get('data_pagamento') or None, valor_base, juros, inpc,
            total, honorarios, liquido, situacao,
            request.form.get('forma_pagamento'), request.form.get('observacao')
        ))
        conn.commit()
        conn.close()
        flash('Parcela adicionada!', 'success')
        return redirect(url_for('acordo_detalhe', id=id))
    conn.close()
    return render_template('parcela_acordo_form.html', acordo=acordo, parcela=None)


@app.route('/parcelas-acordo/<int:id>/editar', methods=['GET', 'POST'])
def parcela_acordo_editar(id):
    conn = get_db()
    parcela = conn.execute('SELECT * FROM parcelas_acordo WHERE id=?', (id,)).fetchone()
    acordo = conn.execute('SELECT * FROM acordos WHERE id=?', (parcela['acordo_id'],)).fetchone()
    if request.method == 'POST':
        valor_base = float(request.form.get('valor_base') or 0)
        juros = float(request.form.get('juros') or 0)
        inpc = float(request.form.get('inpc') or 0)
        total, honorarios, liquido = _calc_parcela_acordo(
            valor_base, juros, inpc, acordo['honorarios_pct']
        )
        situacao = request.form.get('situacao', 'ABERTO')
        conn.execute('''
            UPDATE parcelas_acordo SET descricao=?, vencimento_previsto=?, data_pagamento=?,
            valor_base=?, juros=?, inpc=?, total_corrigido=?, honorarios=?, liquido_credor=?,
            situacao=?, forma_pagamento=?, observacao=? WHERE id=?
        ''', (
            request.form['descricao'], request.form.get('vencimento_previsto'),
            request.form.get('data_pagamento') or None, valor_base, juros, inpc,
            total, honorarios, liquido, situacao,
            request.form.get('forma_pagamento'), request.form.get('observacao'), id
        ))
        conn.commit()
        conn.close()
        flash('Parcela atualizada!', 'success')
        return redirect(url_for('acordo_detalhe', id=parcela['acordo_id']))
    conn.close()
    return render_template('parcela_acordo_form.html', acordo=acordo, parcela=parcela)


@app.route('/parcelas-acordo/<int:id>/excluir', methods=['POST'])
def parcela_acordo_excluir(id):
    conn = get_db()
    parcela = conn.execute('SELECT acordo_id FROM parcelas_acordo WHERE id=?', (id,)).fetchone()
    conn.execute('DELETE FROM parcelas_acordo WHERE id=?', (id,))
    conn.commit()
    conn.close()
    flash('Parcela excluída.', 'warning')
    return redirect(url_for('acordo_detalhe', id=parcela['acordo_id']))


# ─── RELATÓRIOS ───────────────────────────────────────────────────────────────

@app.route('/relatorios/mensal/json')
def relatorio_mensal_json():
    """API para obter dados do relatório mensal em JSON"""
    try:
        mes_referencia = request.args.get('mes', date.today().strftime('%Y-%m'))
        conn = get_db()

        pagamentos = conn.execute('''
            SELECT p.*, i.nome, i.cpf, im.endereco, im.complemento
            FROM pagamentos p
            JOIN inquilinos i ON p.inquilino_id = i.id
            LEFT JOIN imoveis im ON i.imovel_id = im.id
            WHERE p.mes_referencia = ?
            ORDER BY i.nome, p.id
        ''', (mes_referencia,)).fetchall()

        resumo = conn.execute('''
            SELECT
                COUNT(*) as total_pagamentos,
                SUM(CASE WHEN status='pago' THEN 1 ELSE 0 END) as pagos,
                SUM(CASE WHEN status='pendente' THEN 1 ELSE 0 END) as pendentes,
                SUM(CASE WHEN status='atrasado' THEN 1 ELSE 0 END) as atrasados,
                SUM(total) as valor_total,
                SUM(CASE WHEN status='pago' THEN total ELSE 0 END) as valor_pago
            FROM pagamentos
            WHERE mes_referencia = ?
        ''', (mes_referencia,)).fetchone()

        conn.close()

        return jsonify({
            'mes': mes_referencia,
            'resumo': dict(resumo) if resumo else {},
            'pagamentos': [dict(p) for p in pagamentos]
        })
    except Exception as e:
        return jsonify({'erro': str(e)}), 500


@app.route('/relatorios/mensal')
def relatorio_mensal():
    try:
        mes_referencia = request.args.get('mes', date.today().strftime('%Y-%m'))
        conn = get_db()

        pagamentos = conn.execute('''
            SELECT p.*, i.nome, i.cpf, im.endereco, im.complemento
            FROM pagamentos p
            JOIN inquilinos i ON p.inquilino_id = i.id
            LEFT JOIN imoveis im ON i.imovel_id = im.id
            WHERE p.mes_referencia = ?
            ORDER BY i.nome, p.id
        ''', (mes_referencia,)).fetchall()

        resumo = conn.execute('''
            SELECT
                COUNT(*) as total_pagamentos,
                SUM(CASE WHEN status='pago' THEN 1 ELSE 0 END) as pagos,
                SUM(CASE WHEN status='pendente' THEN 1 ELSE 0 END) as pendentes,
                SUM(CASE WHEN status='atrasado' THEN 1 ELSE 0 END) as atrasados,
                SUM(total) as valor_total,
                SUM(CASE WHEN status='pago' THEN total ELSE 0 END) as valor_pago,
                SUM(aluguel) as total_aluguel,
                SUM(CASE WHEN status='pago' THEN aluguel ELSE 0 END) as aluguel_pago,
                SUM(taxa_pintura) as total_pintura,
                SUM(iptu) as total_iptu,
                SUM(taxa_lixo) as total_lixo,
                SUM(gas) as total_gas,
                SUM(internet) as total_internet,
                SUM(taxa_agua) as total_agua,
                SUM(taxa_administracao) as total_admin,
                SUM(desconto_administracao) as total_desconto_admin,
                SUM(CASE WHEN status='pago' THEN (total - aluguel) ELSE 0 END) as encargos_pago,
                SUM(valor_liquido) as valor_liquido_total
            FROM pagamentos
            WHERE mes_referencia = ?
        ''', (mes_referencia,)).fetchone()

        parcelas_acordo = _parcelas_acordo_periodo(conn, mes_referencia)
        conn.close()

        return render_template('relatorio_mensal_print.html',
            mes_referencia=mes_referencia,
            pagamentos=pagamentos,
            resumo=resumo,
            parcelas_acordo=parcelas_acordo,
            hoje=date.today().isoformat()
        )
    except Exception as e:
        return f"Erro ao gerar relatório: {str(e)}", 500


@app.route('/relatorios')
def relatorios():
    ano = request.args.get('ano', date.today().year)
    filtro_inquilino = request.args.get('inquilino_id', '')
    conn = get_db()

    resumo_mensal = conn.execute('''
        SELECT mes_referencia,
               COUNT(*) as total,
               SUM(CASE WHEN status='pago' THEN 1 ELSE 0 END) as pagos,
               SUM(CASE WHEN status='atrasado' THEN 1 ELSE 0 END) as atrasados,
               SUM(CASE WHEN status='pendente' THEN 1 ELSE 0 END) as pendentes,
               SUM(total) as valor_total,
               SUM(CASE WHEN status='pago' THEN total ELSE 0 END) as valor_pago,
               SUM(CASE WHEN status='pago' THEN aluguel ELSE 0 END) as aluguel_pago,
               SUM(CASE WHEN status='pago' THEN (total - aluguel) ELSE 0 END) as encargos_pago
        FROM pagamentos
        WHERE mes_referencia LIKE ?
        GROUP BY mes_referencia
        ORDER BY mes_referencia
    ''', (f'{ano}%',)).fetchall()

    inadimplentes = conn.execute('''
        SELECT i.nome, i.telefone, im.endereco,
               COUNT(p.id) as qtd_atraso,
               SUM(p.total) as valor_total
        FROM pagamentos p
        JOIN inquilinos i ON p.inquilino_id = i.id
        JOIN imoveis im ON i.imovel_id = im.id
        WHERE p.status = 'atrasado'
        GROUP BY i.id
        ORDER BY valor_total DESC
    ''').fetchall()

    anos_disponiveis = conn.execute(
        "SELECT DISTINCT substr(mes_referencia,1,4) as ano FROM pagamentos ORDER BY ano DESC"
    ).fetchall()

    todos_inquilinos = conn.execute('SELECT id, nome FROM inquilinos ORDER BY nome').fetchall()

    resumo_por_inquilino = conn.execute('''
        SELECT i.id, i.nome, im.endereco, i.saldo_anterior,
               COUNT(p.id) as qtd,
               COALESCE(SUM(p.total), 0) as total_cobrado,
               COALESCE(SUM(CASE WHEN p.status='pago' THEN p.total ELSE 0 END), 0) as total_pago,
               COALESCE(SUM(CASE WHEN p.status='pago' THEN p.aluguel ELSE 0 END), 0) as aluguel_pago,
               COALESCE(SUM(CASE WHEN p.status='pago' THEN (p.total - p.aluguel) ELSE 0 END), 0) as outras_taxas_pago,
               COALESCE(SUM(CASE WHEN p.status='pago' THEN COALESCE(p.valor_liquido, p.total) ELSE 0 END), 0) as total_liquido,
               COALESCE(SUM(CASE WHEN p.status IN ('pendente','atrasado') THEN p.total ELSE 0 END), 0) as total_pendente,
               (COALESCE(SUM(CASE WHEN p.status IN ('pendente','atrasado') THEN p.total ELSE 0 END), 0) + i.saldo_anterior) as total_devido,
               MAX(CASE WHEN p.status='pago' THEN p.data_pagamento ELSE NULL END) as ultimo_pagamento
        FROM inquilinos i
        LEFT JOIN imoveis im ON i.imovel_id = im.id
        LEFT JOIN pagamentos p ON p.inquilino_id = i.id AND p.mes_referencia LIKE ?
        GROUP BY i.id
        HAVING qtd > 0 OR i.saldo_anterior > 0
        ORDER BY i.nome
    ''', (f'{ano}%',)).fetchall()

    detalhe_inquilino = None
    detalhe_pagamentos = []
    if filtro_inquilino:
        detalhe_inquilino = conn.execute(
            'SELECT i.*, im.endereco FROM inquilinos i LEFT JOIN imoveis im ON i.imovel_id=im.id WHERE i.id=?',
            (filtro_inquilino,)
        ).fetchone()
        detalhe_pagamentos = conn.execute('''
            SELECT *,
                   COALESCE(valor_liquido, total) as valor_liquido_calc,
                   COALESCE(desconto_administracao, 0) as desconto_administracao_calc,
                   (total - aluguel) as outras_taxas
            FROM pagamentos
            WHERE inquilino_id=? AND mes_referencia LIKE ?
            ORDER BY mes_referencia
        ''', (filtro_inquilino, f'{ano}%')).fetchall()

    parcelas_acordo = _parcelas_acordo_periodo(conn, str(ano))
    conn.close()
    return render_template('relatorios.html',
        parcelas_acordo=parcelas_acordo,
        resumo_mensal=resumo_mensal,
        inadimplentes=inadimplentes,
        anos_disponiveis=[r['ano'] for r in anos_disponiveis],
        ano_selecionado=str(ano),
        todos_inquilinos=todos_inquilinos,
        filtro_inquilino=filtro_inquilino,
        resumo_por_inquilino=resumo_por_inquilino,
        detalhe_inquilino=detalhe_inquilino,
        detalhe_pagamentos=detalhe_pagamentos
    )


# ─── API para preencher valores do inquilino ──────────────────────────────────

@app.route('/api/igpm')
def api_igpm():
    data_inicio_str = request.args.get('data_inicio')
    try:
        if data_inicio_str:
            d_ini = datetime.strptime(data_inicio_str, '%Y-%m-%d').date()
        else:
            d_ini = date.today().replace(year=date.today().year - 1)
        d_fim = date.today()
        url = (
            'https://api.bcb.gov.br/dados/serie/bcdata.sgs.189/dados'
            f"?formato=json&dataInicial={d_ini.strftime('%d/%m/%Y')}&dataFinal={d_fim.strftime('%d/%m/%Y')}"
        )
        with urllib.request.urlopen(url, timeout=10) as resp:
            dados = json.loads(resp.read().decode('utf-8'))
        if not dados:
            return jsonify({'ok': False, 'erro': 'Sem dados retornados para o período.'})
        acumulado = 1.0
        for item in dados:
            valor = float(str(item['valor']).replace(',', '.'))
            acumulado *= (1 + valor / 100)
        percentual = (acumulado - 1) * 100
        return jsonify({'ok': True, 'percentual': round(percentual, 2), 'meses': len(dados)})
    except Exception as e:
        return jsonify({'ok': False, 'erro': str(e)})


@app.route('/api/ler-contrato', methods=['POST'])
def api_ler_contrato():
    arquivo = request.files.get('contrato_arquivo')
    if not arquivo or not arquivo.filename:
        return jsonify({'erro': 'Nenhum arquivo enviado.'}), 400
    try:
        dados = extrair_dados(ler_texto(arquivo.filename, arquivo.read()))
    except ValueError as e:
        return jsonify({'erro': str(e)}), 400
    except Exception:
        app.logger.exception('Falha ao ler contrato')
        return jsonify({'erro': 'Não consegui ler este arquivo.'}), 400
    if not dados:
        return jsonify({'erro': 'Não encontrei dados no contrato (se for foto ou escaneado, não há texto para ler).'}), 400
    return jsonify(dados)


@app.route('/api/inquilino/<int:id>')
def api_inquilino(id):
    conn = get_db()
    inq = conn.execute('SELECT * FROM inquilinos WHERE id=?', (id,)).fetchone()
    conn.close()
    if inq:
        return jsonify(dict(inq))
    return jsonify({}), 404


if __name__ == '__main__':
    init_db()
    migrate_db()
    import socket
    hostname = socket.gethostname()
    local_ip = socket.gethostbyname(hostname)
    print(f"\n{'='*50}")
    print(f"  SISTEMA DE CONTROLE DE ALUGUEIS")
    print(f"{'='*50}")
    print(f"  Acesso no computador: http://localhost:5000")
    print(f"  Acesso no celular:    http://{local_ip}:5000")
    print(f"{'='*50}\n")
    app.run(host='0.0.0.0', port=5000, debug=False)
