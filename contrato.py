"""Extrai do contrato de locação (.docx ou .pdf com texto) os dados do cadastro do inquilino."""
import html
import io
import re
import zipfile

MESES = {'janeiro': 1, 'fevereiro': 2, 'março': 3, 'marco': 3, 'abril': 4, 'maio': 5,
         'junho': 6, 'julho': 7, 'agosto': 8, 'setembro': 9, 'outubro': 10,
         'novembro': 11, 'dezembro': 12}

VALOR = r'R\$\s*(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})'
DATA = r'(\d{1,2})(?:º|°)?\s*(?:de\s+([a-zç]+)\s+de\s+|/(\d{1,2})/)(\d{4})'


def ler_texto(nome_arquivo, conteudo):
    nome = nome_arquivo.lower()
    if nome.endswith('.docx'):
        with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
            xml = z.read('word/document.xml').decode('utf-8')
        xml = re.sub(r'<w:(?:tab|br)\b[^>]*/>', ' ', xml).replace('</w:p>', '\n')
        return html.unescape(re.sub(r'<[^>]+>', '', xml))
    if nome.endswith('.pdf'):
        import pdfplumber
        with pdfplumber.open(io.BytesIO(conteudo)) as pdf:
            return '\n'.join(page.extract_text() or '' for page in pdf.pages)
    raise ValueError('Envie o contrato em Word (.docx) ou PDF para preencher automaticamente.')


def _numero(texto):
    return float(texto.replace('.', '').replace(',', '.'))


def _data(achado):
    if not achado:
        return None
    dia, mes_nome, mes_num, ano = achado.groups()[-4:]
    mes = MESES.get(mes_nome.lower()) if mes_nome else int(mes_num)
    if not mes:
        return None
    return f'{int(ano):04d}-{mes:02d}-{int(dia):02d}'


def extrair_dados(texto):
    t = re.sub(r'\s+', ' ', texto)
    dados, obs = {}, []

    def busca(padrao, alvo=t):
        return re.search(padrao, alvo, re.IGNORECASE)

    # Só o trecho que qualifica o locatário, para não pegar CPF/e-mail do locador
    parte = ''
    inicio = busca(r'como\s+locat[áa]ri[oa]\s+')
    if inicio:
        parte = re.split(r'sob\s+as\s+condi|cl[áa]usula\s*1\b', t[inicio.end():],
                         maxsplit=1, flags=re.IGNORECASE)[0]
        nome = busca(r'^(?:(?:a\s+)?empresa\s+|(?:[oa]\s+)?(?:sra?\.?|senhora?)\s+)?([^,]+),', parte)
        if nome:
            dados['nome'] = nome.group(1).strip()

    # O morador indicado por uma empresa não é o locatário
    morador = busca(r'moradia\s+de\s+seu\s+funcion[áa]ri[oa],?\s+(?:[oa]\s+)?(?:sra?\.?\s+)?([^,]+),'
                    r'.*?CPF\W*(\d{3}\.\d{3}\.\d{3}-\d{2})', parte)
    if morador:
        obs.append(f'Morador: {morador.group(1).strip()} (CPF {morador.group(2)})')

    doc = busca(r'\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}|\d{3}\.\d{3}\.\d{3}-\d{2}', parte)
    if doc:
        dados['cpf'] = doc.group(0)
    email = busca(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', parte)
    if email:
        dados['email'] = email.group(0)
    fone = busca(r'(?:telefone|fone|celular|whatsapp)\D{0,15}(\(?\d{2}\)?\s?9?\s?\d{4}[-\s]?\d{4})', parte)
    if fone:
        dados['telefone'] = fone.group(1)

    clausula1 = busca(r'cl[áa]usula\s*1\b(.*?)(?=cl[áa]usula\s*2\b|$)')
    aluguel = busca(VALOR, clausula1.group(1) if clausula1 else t)
    if aluguel:
        dados['aluguel'] = _numero(aluguel.group(1))
    dia = busca(r'at[ée]\s+o\s+dia\s+(\d{1,2})\b')
    if dia:
        dados['dia_vencimento'] = int(dia.group(1))

    data_inicio = _data(busca(r'inicia(?:-se)?\s+(?:no\s+dia\s+|em\s+)' + DATA))
    if data_inicio:
        dados['data_inicio'] = data_inicio
    data_fim = _data(busca(r'(?:encerrando|encerra|terminando|termina)(?:-se)?\s+(?:no\s+dia\s+|em\s+)' + DATA))
    if data_fim:
        dados['data_fim'] = data_fim

    pintura = busca(VALOR + r'\s*(?:\([^)]*\))?[^.]{0,80}?pintura([^.]*)')
    if pintura:
        dados['taxa_pintura'] = _numero(pintura.group(1))
        if data_fim and re.search(r'(?:final|t[ée]rmino|fim)\s+do\s+contrato', pintura.group(2), re.IGNORECASE):
            dados['pintura_forma'] = 'parcelado'
            dados['pintura_n_parcelas'] = 1
            dados['pintura_mes_inicio'] = int(data_fim[5:7])

    condominio = busca(VALOR + r'\s*(?:\([^)]*\))?[^.]{0,60}?condom[íi]nio')
    if condominio:
        obs.append(f'Condomínio R$ {condominio.group(1)} (conforme contrato)')

    apto = busca(r'(?:apartamento|apto\.?)\s*(?:n[º°o]\.?\s*)?(\d+)')
    if apto:
        dados['apto'] = apto.group(1)
    if obs:
        dados['observacao'] = '; '.join(obs)
    return dados
