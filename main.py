from flask import Flask, request, send_file, jsonify
from flask_cors import CORS
import io, os, subprocess, tempfile, base64, requests
from datetime import datetime
from html import escape as html_escape
from docx import Document
from docx.shared import Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
import openpyxl
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from pypdf import PdfReader, PdfWriter
from documents_pdf import register_document_routes
from bons_cadeaux import register_bons_cadeaux_routes
from dossier_routes import register_dossier_routes
from accueil_routes import register_accueil_routes
from anniversaires_routes import register_anniversaires_routes
from rappel_facturation import register_rappel_facturation_routes
from rappels_bls import register_rappels_bls_routes
from auth_routes import register_auth_routes
from materiel_clients import register_materiel_clients_routes
from mail_fiche_salaire import build_fiche_salaire_email
from attestation_pdf import build_attestation_pdf


def is_cours_src(cours):
    """Seuls les cours BLS-AED-SRC donnent droit au certificat SRC."""
    return 'BLS-AED-SRC' in (cours or '')

app = Flask(__name__)
CORS(app, origins=['https://portail.swissvf.ch', 'https://svf-portail.pages.dev'], expose_headers=['X-Token'])

CERT_COMPLET = base64.b64decode(open('/app/cert_complet.b64').read())
CERT_COMPACT = base64.b64decode(open('/app/cert_compact.b64').read())
FICHE_PRESENCE = base64.b64decode(open('/app/fiche_presence.b64').read())
FICHE_SALAIRE = base64.b64decode(open('/app/fiche_salaire.b64').read())
LOGO_SVF = base64.b64decode(open('/app/logo_svf.b64').read())
ORS_API_KEY = os.environ.get('ORS_API_KEY', '')

def clear_para(para):
    for run in para.runs:
        run.text = ''

def set_center(para):
    pPr = para._p.get_or_add_pPr()
    # Enlever jc existant
    for existing in pPr.findall(qn('w:jc')):
        pPr.remove(existing)
    jc = OxmlElement('w:jc')
    jc.set(qn('w:val'), 'center')
    pPr.append(jc)

def add_run(para, text, size_pt, bold=False, italic=False, color=None):
    run = para.add_run(text)
    run.font.size = Pt(size_pt)
    run.bold = bold
    run.italic = italic
    if color:
        run.font.color.rgb = RGBColor(*color)
    return run

def _replace_token(doc, token, value):
    """Remplace un jeton {{...}} par sa valeur, dans les paragraphes du corps
    ET dans les tableaux (le nouveau template de certificat place certains
    jetons dans le tableau des signatures)."""
    def _scan(paragraphs):
        for p in paragraphs:
            for run in p.runs:
                if token in run.text:
                    run.text = run.text.replace(token, value)
    _scan(doc.paragraphs)
    for t in doc.tables:
        for row in t.rows:
            for cell in row.cells:
                _scan(cell.paragraphs)

def _strip_border(cell):
    p = cell.paragraphs[0]
    pPr = p._p.find(qn('w:pPr'))
    if pPr is not None:
        pBdr = pPr.find(qn('w:pBdr'))
        if pBdr is not None:
            pPr.remove(pBdr)

def _set_cell(cell, text):
    p = cell.paragraphs[0]
    if p.runs:
        p.runs[0].text = text
        for r in p.runs[1:]:
            r.text = ''

def _fill_instructeurs(doc, instructeurs):
    """Remplit le bloc des instructeurs sous la signature : 1 = colonne droite
    (sous Direction du cours), 2 = gauche + droite, 3-4 = lignes supplementaires."""
    import copy
    t = doc.tables[0]
    tr_sig, tr_role = t.rows[2]._tr, t.rows[3]._tr
    n = len(instructeurs)
    if n == 0:
        _set_cell(t.rows[2].cells[2], '')
        _set_cell(t.rows[3].cells[2], '')
        _strip_border(t.rows[2].cells[2])
        return
    # lignes supplementaires si > 2 instructeurs
    pairs = (n + 1) // 2
    last = tr_role
    for _ in range(pairs - 1):
        n_sig, n_role = copy.deepcopy(tr_sig), copy.deepcopy(tr_role)
        last.addnext(n_sig)
        n_sig.addnext(n_role)
        last = n_role
    from docx.table import _Row
    rows = [_Row(tr, t) for tr in t._tbl.tr_lst][2:]
    # cellule gauche = copie de la cellule droite (meme style)
    for k in range(pairs):
        for off in (0, 1):
            src_tc = rows[2*k+off].cells[2]._tc
            dst_tc = rows[2*k+off].cells[0]._tc
            dst_tc.getparent().replace(dst_tc, copy.deepcopy(src_tc))
    rows = [_Row(tr, t) for tr in t._tbl.tr_lst][2:]
    # ordre : 1 seul -> droite ; sinon gauche puis droite
    slots = []
    for k in range(pairs):
        slots += [(k, 0), (k, 2)]
    if n == 1:
        slots = [(0, 2)]
    elif n % 2 == 1:
        slots = slots[:n-1] + [(pairs-1, 2)] if n > 2 else slots[:n]
    used = set()
    for name, (k, c) in zip(instructeurs, slots):
        _set_cell(rows[2*k].cells[c], name)
        _set_cell(rows[2*k+1].cells[c], 'Instructeur-trice')
        used.add((k, c))
    for k in range(pairs):
        for c in (0, 2):
            if (k, c) not in used:
                _set_cell(rows[2*k].cells[c], '')
                _set_cell(rows[2*k+1].cells[c], '')
                _strip_border(rows[2*k].cells[c])

def _fill_certificate(template_bytes, data):
    doc = Document(io.BytesIO(template_bytes))
    civ = 'Madame' if normalize_civilite(data['civilite']) else 'Monsieur'
    nom_complet = f"{data['prenom']} {data['nom']}"
    date_cours = datetime.strptime(data['date_cours'], '%Y-%m-%d').strftime('%d.%m.%Y')
    formateur = data['formateur']
    formateur2 = data.get('formateur2')

    _replace_token(doc, '{{CIVILITE}}', civ)
    _replace_token(doc, '{{NOM_COMPLET}}', nom_complet)
    _replace_token(doc, '{{DATE_COURS}}', date_cours)
    _replace_token(doc, '{{SIGNATURE}}', formateur)
    # Instructeurs : liste (0 a 4). Compat ancienne API : formateur2 seul.
    instructeurs = data.get('instructeurs')
    if instructeurs is None:
        instructeurs = [formateur2] if formateur2 else []
    instructeurs = [i for i in instructeurs if i][:4]
    _fill_instructeurs(doc, instructeurs)

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()

def fill_complet(data):
    return _fill_certificate(CERT_COMPLET, data)

def fill_compact(data):
    return _fill_certificate(CERT_COMPACT, data)

def fill_fiche_presence(data):
    wb = openpyxl.load_workbook(io.BytesIO(FICHE_PRESENCE))
    ws = wb.active

    societe = data.get('societe', '') or ''
    adresse = data.get('adresse', '') or ''
    date_cours = data.get('date_cours', '')

    ws['B3'] = societe
    ws['B4'] = adresse
    if date_cours:
        try:
            ws['G6'] = datetime.strptime(date_cours, '%Y-%m-%d').strftime('%d.%m.%Y')
        except ValueError:
            ws['G6'] = date_cours

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()

def convert_to_pdf(docx_bytes):
    with tempfile.TemporaryDirectory() as tmpdir:
        docx_path = os.path.join(tmpdir, 'cert.docx')
        with open(docx_path, 'wb') as f:
            f.write(docx_bytes)
        result = subprocess.run(
            ['libreoffice', '--headless', '--convert-to', 'pdf', '--outdir', tmpdir, docx_path],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            raise Exception(f'LibreOffice error: {result.stderr}')
        pdf_path = docx_path.replace('.docx', '.pdf')
        with open(pdf_path, 'rb') as f:
            return f.read()

def convert_xlsx_to_pdf(xlsx_bytes):
    """Identique a convert_to_pdf mais pour un fichier .xlsx (fiche de salaire)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        xlsx_path = os.path.join(tmpdir, 'fiche.xlsx')
        with open(xlsx_path, 'wb') as f:
            f.write(xlsx_bytes)
        result = subprocess.run(
            ['libreoffice', '--headless', '--convert-to', 'pdf', '--outdir', tmpdir, xlsx_path],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            raise Exception(f'LibreOffice error: {result.stderr}')
        pdf_path = xlsx_path.replace('.xlsx', '.pdf')
        with open(pdf_path, 'rb') as f:
            return f.read()

def stamp_logo(pdf_bytes, x=57, y=655, width=162, height=76):
    """Superpose le logo SVF sur la 1ère page d'un PDF, indépendamment de
    LibreOffice (qui ne restitue pas toujours de façon fiable les images
    intégrées dans le xlsx source lors de la conversion headless).
    Coordonnées par défaut calées sur l'emplacement du logo dans le template
    fiche_salaire (repère bas-gauche, en points, page A4)."""
    reader = PdfReader(io.BytesIO(pdf_bytes))
    page = reader.pages[0]
    page_w = float(page.mediabox.width)
    page_h = float(page.mediabox.height)

    overlay_buf = io.BytesIO()
    c = canvas.Canvas(overlay_buf, pagesize=(page_w, page_h))
    c.drawImage(ImageReader(io.BytesIO(LOGO_SVF)), x, y, width=width, height=height,
                preserveAspectRatio=True, mask='auto')
    c.save()
    overlay_buf.seek(0)
    overlay_page = PdfReader(overlay_buf).pages[0]
    page.merge_page(overlay_page)

    writer = PdfWriter()
    writer.add_page(page)
    for p in reader.pages[1:]:
        writer.add_page(p)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


MOIS_LABELS = {
    1: 'Janvier', 2: 'Février', 3: 'Mars', 4: 'Avril', 5: 'Mai', 6: 'Juin',
    7: 'Juillet', 8: 'Août', 9: 'Septembre', 10: 'Octobre', 11: 'Novembre', 12: 'Décembre',
    13: 'Gratification'
}


def normalize_civilite(val):
    """Tolère 'F', 'Madame', 'Femme', 'f', etc. — n'importe quelle valeur
    commençant par F/f ou contenant 'adame' est traitée comme féminin.
    Tout le reste (y compris vide/None) est traité comme masculin."""
    v = str(val or '').strip().lower()
    return v.startswith('f') or 'adame' in v

def fill_fiche_salaire(data):
    wb = openpyxl.load_workbook(io.BytesIO(FICHE_SALAIRE))
    ws = wb['fiche']

    civ = 'Madame' if normalize_civilite(data.get('civilite')) else 'Monsieur'
    date_emission = datetime.now().strftime('%d.%m.%Y')

    ws['D1'] = f'Yverdon-les-Bains le {date_emission}'
    ws['D9'] = civ
    ws['D10'] = data.get('nom_complet', '')
    ws['D11'] = data.get('adresse', '')
    ws['D12'] = data.get('npa_localite', '')
    ws['B15'] = data.get('avs_no', '')
    ws['B16'] = data.get('date_naissance', '')
    ws['B19'] = MOIS_LABELS.get(int(data.get('mois', 1)), '')
    ws['B20'] = f"Année {data.get('annee', '')}"

    iban = (data.get('iban') or '').strip()
    ws['B48'] = f"IBAN : {iban}" if iban else "IBAN non renseigné dans la fiche formateur"


    ws['B25'] = data.get('taux_horaire', 0)
    ws['C25'] = data.get('heures_total', 0)
    ws['E27'] = data.get('forfaits_ponctuels_montant', 0)
    ws['C28'] = data.get('materiel_nombre', 0)

    ws['C40'] = data.get('repas_nombre', 0)
    ws['C41'] = data.get('km_total', 0)
    ws['E41'] = data.get('km_montant', 0)

    from copy import copy as _copy_style

    ws['B45'] = ''

    # Récap des cours : une ligne par cours (au lieu d'un seul texte concaténé
    # qui débordait de la page). On insère des lignes supplémentaires si besoin
    # pour ne jamais rien couper, quel que soit le nombre de cours du mois.
    # Seul le libellé "Cours donné le :" (colonne A) doit rester en gras — les
    # valeurs (colonne B) sont explicitement remises en non-gras, car la
    # cellule B45 du template héritait à tort du gras de la colonne A.
    lignes = data.get('recap_lignes') or ([data['recap_cours']] if data.get('recap_cours') else [])
    if lignes:
        ws['B45'] = lignes[0]
        b45_font = _copy_style(ws['B45'].font)
        b45_font.bold = False
        ws['B45'].font = b45_font
        if len(lignes) > 1:
            ws.insert_rows(46, len(lignes) - 1)
            for i, ligne in enumerate(lignes[1:], start=46):
                cell = ws[f'B{i}']
                cell.value = ligne
                new_font = _copy_style(b45_font)
                cell.font = new_font

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


@app.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'})

@app.route('/generate-cert', methods=['POST'])
def generate_cert():
    try:
        data = request.json
        for field in ['prenom', 'nom', 'civilite', 'cours', 'date_cours', 'formateur']:
            if field not in data:
                return jsonify({'error': f'Champ manquant: {field}'}), 400

        cours = data['cours'] or ''
        if not is_cours_src(cours):
            # Cours non certifié SRC (pédiatrie, sur mesure...) : attestation de participation
            pdf_bytes = build_attestation_pdf(data, LOGO_SVF, normalize_civilite(data['civilite']))
            filename = f"Attestation_{data['prenom']}_{data['nom']}.pdf"
            return send_file(io.BytesIO(pdf_bytes), mimetype='application/pdf',
                             as_attachment=True, download_name=filename)

        if 'Complet' in cours:
            docx_bytes = fill_complet(data)
        else:
            docx_bytes = fill_compact(data)

        pdf_bytes = convert_to_pdf(docx_bytes)
        filename = f"Certificat_{data['prenom']}_{data['nom']}.pdf"
        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype='application/pdf',
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/generate-fiche-presence', methods=['POST'])
def generate_fiche_presence():
    try:
        data = request.json or {}
        xlsx_bytes = fill_fiche_presence(data)
        date_cours = data.get('date_cours', '')
        filename = f"Fiche_presence_{date_cours}.xlsx" if date_cours else "Fiche_presence.xlsx"
        return send_file(
            io.BytesIO(xlsx_bytes),
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ==================== EMAIL ====================

BREVO_API_KEY = os.environ.get('BREVO_API_KEY', '')

# Devis & factures (PDF + envoi email + QR-facture)
register_document_routes(app, LOGO_SVF, BREVO_API_KEY)
register_bons_cadeaux_routes(app, LOGO_SVF, BREVO_API_KEY)
register_dossier_routes(app)
register_accueil_routes(app, convert_to_pdf, BREVO_API_KEY)
register_anniversaires_routes(app, BREVO_API_KEY)
register_rappel_facturation_routes(app, BREVO_API_KEY)
register_rappels_bls_routes(app, BREVO_API_KEY)
register_auth_routes(app)
register_materiel_clients_routes(app, BREVO_API_KEY)

def send_email_formateur(formateur_email, formateur_nom, cours_data):
    """Envoyer un email de notification au formateur"""
    if not formateur_email:
        return False
    
    date_f = datetime.strptime(cours_data['date_cours'], '%Y-%m-%d').strftime('%d.%m.%Y')
    
    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 20px; text-align: center;">
            <h1 style="color: white; margin: 0; font-size: 24px;">SWISS ViTa Form</h1>
            <p style="color: rgba(255,255,255,0.85); margin: 5px 0 0 0;">Nouveau cours assigné</p>
        </div>
        <div style="padding: 30px; background: #f9f9f9;">
            <p>Bonjour {formateur_nom},</p>
            <p>Un nouveau cours vous a été assigné. Voici les informations :</p>
            <div style="background: white; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 4px solid #c0392b;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr><td style="padding: 8px 0; color: #888; width: 140px;">Type de cours</td><td style="padding: 8px 0; font-weight: bold;">{cours_data['type_cours']}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Date</td><td style="padding: 8px 0; font-weight: bold;">{date_f}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Horaire</td><td style="padding: 8px 0;">{cours_data['heure_debut']} – {cours_data['heure_fin']}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Lieu</td><td style="padding: 8px 0;">{cours_data['lieu']}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Participants prévus</td><td style="padding: 8px 0;">{cours_data.get('nb_participants_prevus', '—')}</td></tr>
                </table>
            </div>
            {f'<div style="background: #e6f1fb; border-radius: 8px; padding: 16px; margin: 16px 0;"><strong>Notes :</strong><br><pre style="font-family: Arial; white-space: pre-wrap; margin: 8px 0 0 0;">{cours_data["notes"]}</pre></div>' if cours_data.get('notes') else ''}
            <p>Veuillez confirmer votre présence en vous connectant au portail :</p>
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: bold;">Accéder au portail</a>
            </div>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """
    
    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": formateur_email, "name": formateur_nom}],
        "subject": f"Cours assigné : {cours_data['type_cours']} — {date_f}",
        "htmlContent": html_content
    }
    
    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO formateur] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text

@app.route('/send-notification', methods=['POST'])
def send_notification():
    try:
        data = request.json
        formateur_email = data.get('formateur_email', '')
        formateur_nom = data.get('formateur_nom', '')
        cours = data.get('cours', {})
        
        if not formateur_email:
            return jsonify({'error': 'Email formateur manquant'}), 400
        
        success, detail = send_email_formateur(formateur_email, formateur_nom, cours)
        if success:
            return jsonify({'status': 'sent'})
        else:
            return jsonify({'error': 'Echec envoi email', 'detail': detail}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def send_email_modification_cours(formateur_email, formateur_nom, cours_data, changements):
    """Informe un formateur/une formatrice d'un changement de date/heure/lieu sur un cours déjà assigné.
    changements : liste de dicts {label, ancien, nouveau}"""
    if not formateur_email:
        return False, 'email manquant'

    date_f = datetime.strptime(cours_data['date_cours'], '%Y-%m-%d').strftime('%d.%m.%Y')

    lignes_changements = ''.join([
        f"""<tr>
            <td style="padding: 8px 0; color: #888; width: 140px;">{c['label']}</td>
            <td style="padding: 8px 0;"><span style="text-decoration: line-through; color: #a32d2d;">{c['ancien']}</span> → <span style="font-weight: bold; color: #3b6d11;">{c['nouveau']}</span></td>
        </tr>"""
        for c in changements
    ])

    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 20px; text-align: center;">
            <h1 style="color: white; margin: 0; font-size: 24px;">SWISS ViTa Form</h1>
            <p style="color: rgba(255,255,255,0.85); margin: 5px 0 0 0;">Modification d'un cours assigné</p>
        </div>
        <div style="padding: 30px; background: #f9f9f9;">
            <p>Bonjour {formateur_nom},</p>
            <p>Un cours qui vous est assigné a été modifié :</p>
            <div style="background: white; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 4px solid #c0392b;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr><td style="padding: 8px 0; color: #888; width: 140px;">Type de cours</td><td style="padding: 8px 0; font-weight: bold;">{cours_data['type_cours']}</td></tr>
                    {lignes_changements}
                </table>
            </div>
            <p>Aucune nouvelle confirmation de votre part n'est nécessaire — cette information est juste à titre indicatif.</p>
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: bold;">Accéder au portail</a>
            </div>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """

    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": formateur_email, "name": formateur_nom}],
        "subject": f"Cours modifié : {cours_data['type_cours']} — {date_f}",
        "htmlContent": html_content
    }

    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO modification cours] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text


@app.route('/send-modification-cours', methods=['POST'])
def send_modification_cours():
    """Envoie un email groupé aux formateurs/formatrices déjà assignés à un cours modifié (date/heure/lieu)"""
    try:
        data = request.json or {}
        formateurs = data.get('formateurs', [])
        cours = data.get('cours', {})
        changements = data.get('changements', [])

        if not formateurs:
            return jsonify({'error': 'Liste de formateurs vide'}), 400
        if not cours.get('date_cours') or not cours.get('type_cours'):
            return jsonify({'error': 'Données du cours incomplètes'}), 400
        if not changements:
            return jsonify({'error': 'Aucun changement fourni'}), 400

        sent = 0
        errors = []
        for f in formateurs:
            email = f.get('email', '')
            nom = f.get('nom', '')
            if not email:
                continue
            success, detail = send_email_modification_cours(email, nom, cours, changements)
            if success:
                sent += 1
            else:
                errors.append({'email': email, 'detail': detail})

        return jsonify({'status': 'done', 'sent': sent, 'total': len(formateurs), 'errors': errors})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def send_email_client_welcome(client_email, client_nom, login, mot_de_passe):
    """Envoyer un email de bienvenue au nouveau client avec ses identifiants"""
    if not client_email:
        return False

    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 20px; text-align: center;">
            <h1 style="color: white; margin: 0; font-size: 24px;">SWISS ViTa Form</h1>
            <p style="color: rgba(255,255,255,0.85); margin: 5px 0 0 0;">Bienvenue</p>
        </div>
        <div style="padding: 30px; background: #f9f9f9;">
            <p>Bonjour,</p>
            <p>Bienvenue chez Swiss ViTa Form ! Un espace client a été créé pour <strong>{client_nom}</strong> sur notre portail.</p>
            <p>Voici vos identifiants de connexion :</p>
            <div style="background: white; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 4px solid #c0392b;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr><td style="padding: 8px 0; color: #888; width: 140px;">Identifiant</td><td style="padding: 8px 0; font-weight: bold;">{login}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Mot de passe</td><td style="padding: 8px 0; font-weight: bold;">{mot_de_passe}</td></tr>
                </table>
            </div>
            <p>Vous pouvez vous connecter dès maintenant pour consulter vos cours à venir et télécharger les certificats de vos participants :</p>
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: bold;">Accéder au portail</a>
            </div>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """

    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": client_email, "name": client_nom}],
        "subject": "Bienvenue chez Swiss ViTa Form — vos identifiants",
        "htmlContent": html_content
    }

    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO client welcome] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text


@app.route('/send-welcome-client', methods=['POST'])
def send_welcome_client():
    try:
        data = request.json
        client_email = data.get('client_email', '')
        client_nom = data.get('client_nom', '')
        login = data.get('login', '')
        mot_de_passe = data.get('mot_de_passe', '')

        if not client_email:
            return jsonify({'error': 'Email client manquant'}), 400

        success, detail = send_email_client_welcome(client_email, client_nom, login, mot_de_passe)
        if success:
            return jsonify({'status': 'sent'})
        else:
            return jsonify({'error': 'Echec envoi email', 'detail': detail}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


WEBHOOK_SECRET = os.environ.get('WEBHOOK_SECRET', '')


def send_email_formateur_welcome(formateur_email, formateur_nom, login, mot_de_passe):
    """Envoyer un email de bienvenue au nouveau formateur avec ses identifiants"""
    if not formateur_email:
        return False, 'Email manquant'

    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 20px; text-align: center;">
            <h1 style="color: white; margin: 0; font-size: 24px;">SWISS ViTa Form</h1>
            <p style="color: rgba(255,255,255,0.85); margin: 5px 0 0 0;">Bienvenue</p>
        </div>
        <div style="padding: 30px; background: #f9f9f9;">
            <p>Bonjour {formateur_nom},</p>
            <p>Bienvenue chez Swiss ViTa Form ! Un accès au portail formateur a été créé pour vous.</p>
            <p>Voici vos identifiants de connexion :</p>
            <div style="background: white; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 4px solid #c0392b;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr><td style="padding: 8px 0; color: #888; width: 140px;">Identifiant</td><td style="padding: 8px 0; font-weight: bold;">{login}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Mot de passe</td><td style="padding: 8px 0; font-weight: bold;">{mot_de_passe}</td></tr>
                </table>
            </div>
            <p>Vous pouvez vous connecter dès maintenant pour consulter vos cours assignés :</p>
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: bold;">Accéder au portail</a>
            </div>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """

    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": formateur_email, "name": formateur_nom}],
        "subject": "Bienvenue chez Swiss ViTa Form — vos identifiants",
        "htmlContent": html_content
    }

    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO formateur welcome] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text


@app.route('/webhook-new-formateur', methods=['POST'])
def webhook_new_formateur():
    try:
        # Vérification du secret partagé (header configuré côté Supabase)
        if WEBHOOK_SECRET:
            incoming_secret = request.headers.get('X-Webhook-Secret', '')
            if incoming_secret != WEBHOOK_SECRET:
                return jsonify({'error': 'Non autorisé'}), 401

        data = request.json or {}
        # Supabase envoie {"type":"INSERT","table":"formateurs","record":{...}}
        record = data.get('record', data)
        # Nouvel instructeur créé avec parcours d'accueil : l'e-mail de bienvenue est envoyé par /accueil
        if record.get('accueil_statut') == 'en_cours':
            return jsonify({'status': 'skipped', 'reason': 'parcours accueil'})

        formateur_email = record.get('email', '')
        prenom = record.get('prenom', '')
        nom = record.get('nom', '')
        formateur_nom = f'{prenom} {nom}'.strip()
        login = record.get('login', '')
        mot_de_passe = record.get('mot_de_passe', '')

        if not formateur_email:
            return jsonify({'error': 'Email formateur manquant dans le webhook'}), 400

        success, detail = send_email_formateur_welcome(formateur_email, formateur_nom, login, mot_de_passe)
        if success:
            return jsonify({'status': 'sent'})
        else:
            return jsonify({'error': 'Echec envoi email', 'detail': detail}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def send_email_nouveau_cours_disponible(formateur_email, formateur_nom, cours_data):
    """Informe un formateur/une formatrice qu'un nouveau cours est ouvert aux candidatures"""
    if not formateur_email:
        return False, 'email manquant'

    date_f = datetime.strptime(cours_data['date_cours'], '%Y-%m-%d').strftime('%d.%m.%Y')
    # Journée en plusieurs sessions : on liste uniquement celles où il manque un instructeur / une instructrice
    sessions = [str(x) for x in (cours_data.get('sessions_ouvertes') or []) if x][:6]
    if sessions:
        horaire_html = ('<tr><td style="padding: 8px 0; color: #888; vertical-align: top;">Sessions ouvertes</td><td style="padding: 8px 0;">'
                        + '<br>'.join(html_escape(x) for x in sessions) + '</td></tr>')
    else:
        horaire_html = f"<tr><td style=\"padding: 8px 0; color: #888;\">Horaire</td><td style=\"padding: 8px 0;\">{cours_data.get('heure_debut', '—')} – {cours_data.get('heure_fin', '—')}</td></tr>"

    if cours_data.get('relance'):
        return _email_relance_instructeurs(formateur_email, formateur_nom, cours_data, date_f, horaire_html)

    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 20px; text-align: center;">
            <h1 style="color: white; margin: 0; font-size: 24px;">SWISS ViTa Form</h1>
            <p style="color: rgba(255,255,255,0.85); margin: 5px 0 0 0;">Nouveau cours disponible</p>
        </div>
        <div style="padding: 30px; background: #f9f9f9;">
            <p>Bonjour {formateur_nom},</p>
            <p>Un nouveau cours est ouvert aux inscriptions des formateurs et formatrices. Voici les informations :</p>
            <div style="background: white; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 4px solid #c0392b;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr><td style="padding: 8px 0; color: #888; width: 140px;">Type de cours</td><td style="padding: 8px 0; font-weight: bold;">{cours_data['type_cours']}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Date</td><td style="padding: 8px 0; font-weight: bold;">{date_f}</td></tr>
                    {horaire_html}
                    <tr><td style="padding: 8px 0; color: #888;">Lieu</td><td style="padding: 8px 0;">{cours_data.get('lieu', '—')}</td></tr>
                </table>
            </div>
            <p>Si vous êtes disponible et intéressé(e), vous pouvez vous porter candidat(e) directement depuis le portail. Votre demande sera ensuite validée par l'administration.</p>
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: bold;">Accéder au portail</a>
            </div>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """

    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": formateur_email, "name": formateur_nom}],
        "subject": f"Nouveau cours disponible : {cours_data['type_cours']} — {date_f}",
        "htmlContent": html_content
    }

    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO nouveau cours disponible] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text


RELANCE_SUJETS = [
    "🚑 Code rouge : un cours cherche son instructeur·trice !",
    "🆘 Avis de recherche : instructeur·trice motivé·e pour le {date}",
    "🫀 30 compressions, 2 insufflations… et 1 instructeur·trice, svp !",
    "📣 SOS mannequins en détresse le {date}",
]
RELANCE_ACCROCHES = [
    "Nos mannequins se sentent un peu seuls : ils n'ont encore personne pour leur apprendre la vie.",
    "Le DAE est chargé, les mannequins sont prêts, le café est en route… il ne manque plus que toi !",
    "Promis, les mannequins ne mordent pas (et ils ne se plaignent jamais de la pause).",
    "Notre défibrillateur a déjà analysé la situation : choc recommandé… d'enthousiasme !",
]


def _email_relance_instructeurs(formateur_email, formateur_nom, cours_data, date_f, horaire_html):
    """Relance « sympa » quand un cours proche n'a pas encore tous ses instructeurs."""
    import random
    prenom = html_escape((formateur_nom or '').split(' ')[0] or 'toi')
    try:
        manquants = max(1, int(cours_data.get('manquants') or 1))
    except (TypeError, ValueError):
        manquants = 1
    try:
        jours = int(cours_data.get('jours'))
    except (TypeError, ValueError):
        jours = None
    quand = ("aujourd'hui" if jours == 0 else 'demain' if jours == 1 else f'dans {jours} jours') if jours is not None else f'le {date_f}'
    manque = 'un instructeur ou une instructrice' if manquants == 1 else f'{manquants} instructeurs·trices'
    accroche = random.choice(RELANCE_ACCROCHES)
    sujet = random.choice(RELANCE_SUJETS).format(date=date_f)
    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 22px; text-align: center;">
            <div style="font-size: 38px; line-height: 1;">🚑🙋</div>
            <h1 style="color: white; margin: 8px 0 0 0; font-size: 22px;">Un cours a besoin de toi !</h1>
        </div>
        <div style="padding: 28px 30px; background: #f9f9f9; font-size: 15px; line-height: 1.55;">
            <p>Salut {prenom} !</p>
            <p>Petit appel à l'aide : le cours ci-dessous a lieu <b>{quand}</b> et il lui manque encore <b>{manque}</b>.</p>
            <p style="background: #fff6e5; border-radius: 8px; padding: 12px 14px; color: #8a5a00;">😄 {html_escape(accroche)}</p>
            <div style="background: white; border-radius: 8px; padding: 18px 20px; margin: 18px 0; border-left: 4px solid #c0392b;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr><td style="padding: 7px 0; color: #888; width: 140px;">Cours</td><td style="padding: 7px 0; font-weight: bold;">{html_escape(cours_data['type_cours'])}</td></tr>
                    <tr><td style="padding: 7px 0; color: #888;">Date</td><td style="padding: 7px 0; font-weight: bold;">{date_f}</td></tr>
                    {horaire_html}
                    <tr><td style="padding: 7px 0; color: #888;">Lieu</td><td style="padding: 7px 0;">{html_escape(cours_data.get('lieu') or '—')}</td></tr>
                </table>
            </div>
            <p>Tu es dispo ? Un petit clic sur le portail (onglet <b>Cours disponibles</b>) et c'est réglé. 🙌</p>
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 13px 30px; border-radius: 8px; text-decoration: none; font-weight: bold;">Je me propose 🙋</a>
            </div>
            <p style="font-size: 13px; color: #888;">Pas dispo cette fois ? Aucun souci, ignore simplement ce message… et merci quand même ! 😉<br>Vincent</p>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """
    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": formateur_email, "name": formateur_nom}],
        "subject": sujet,
        "htmlContent": html_content
    }
    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload, timeout=20
    )
    print(f'[BREVO relance instructeurs] status={response.status_code}')
    return response.status_code == 201, response.text


@app.route('/send-nouveau-cours-formateurs', methods=['POST'])
def send_nouveau_cours_formateurs():
    """Envoie un email groupé à une liste de formateurs/formatrices pour un cours nouvellement visible"""
    try:
        data = request.json or {}
        formateurs = data.get('formateurs', [])
        cours = data.get('cours', {})

        if not formateurs:
            return jsonify({'error': 'Liste de formateurs vide'}), 400
        if not cours.get('date_cours') or not cours.get('type_cours'):
            return jsonify({'error': 'Données du cours incomplètes'}), 400

        sent = 0
        errors = []
        for f in formateurs:
            email = f.get('email', '')
            nom = f.get('nom', '')
            if not email:
                continue
            success, detail = send_email_nouveau_cours_disponible(email, nom, cours)
            if success:
                sent += 1
            else:
                errors.append({'email': email, 'detail': detail})

        return jsonify({'status': 'done', 'sent': sent, 'total': len(formateurs), 'errors': errors})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def send_email_candidature_refusee(formateur_email, formateur_nom, cours_data):
    """Informe un formateur/une formatrice que sa candidature n'a pas été retenue"""
    if not formateur_email:
        return False, 'email manquant'

    date_f = datetime.strptime(cours_data['date_cours'], '%Y-%m-%d').strftime('%d.%m.%Y')

    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 20px; text-align: center;">
            <h1 style="color: white; margin: 0; font-size: 24px;">SWISS ViTa Form</h1>
            <p style="color: rgba(255,255,255,0.85); margin: 5px 0 0 0;">Réponse à votre candidature</p>
        </div>
        <div style="padding: 30px; background: #f9f9f9;">
            <p>Bonjour {formateur_nom},</p>
            <p>Merci pour votre intérêt pour le cours ci-dessous. Malheureusement, votre candidature n'a pas pu être retenue cette fois-ci :</p>
            <div style="background: white; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 4px solid #c0392b;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr><td style="padding: 8px 0; color: #888; width: 140px;">Type de cours</td><td style="padding: 8px 0; font-weight: bold;">{cours_data['type_cours']}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Date</td><td style="padding: 8px 0; font-weight: bold;">{date_f}</td></tr>
                </table>
            </div>
            <p>N'hésitez pas à consulter le portail régulièrement pour découvrir d'autres cours disponibles.</p>
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: bold;">Accéder au portail</a>
            </div>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """

    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": formateur_email, "name": formateur_nom}],
        "subject": f"Candidature non retenue : {cours_data['type_cours']} — {date_f}",
        "htmlContent": html_content
    }

    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO candidature refusee] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text


@app.route('/send-candidature-refusee', methods=['POST'])
def send_candidature_refusee():
    try:
        data = request.json or {}
        formateur_email = data.get('formateur_email', '')
        formateur_nom = data.get('formateur_nom', '')
        cours = data.get('cours', {})

        if not formateur_email:
            return jsonify({'error': 'Email formateur manquant'}), 400

        success, detail = send_email_candidature_refusee(formateur_email, formateur_nom, cours)
        if success:
            return jsonify({'status': 'sent'})
        else:
            return jsonify({'error': 'Echec envoi email', 'detail': detail}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/send-welcome-formateur', methods=['POST'])
def send_welcome_formateur_manual():
    """Renvoi manuel de l'email de bienvenue depuis le portail admin (pour les formateurs déjà existants)"""
    try:
        data = request.json or {}
        formateur_email = data.get('formateur_email', '')
        formateur_nom = data.get('formateur_nom', '')
        login = data.get('login', '')
        mot_de_passe = data.get('mot_de_passe', '')

        if not formateur_email:
            return jsonify({'error': 'Email formateur manquant'}), 400

        success, detail = send_email_formateur_welcome(formateur_email, formateur_nom, login, mot_de_passe)
        if success:
            return jsonify({'status': 'sent'})
        else:
            return jsonify({'error': 'Echec envoi email', 'detail': detail}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def send_email_signalement(sig_type, description, formateur_nom):
    """Envoyer un email pour un signalement (matériel) ou une idée"""
    label = 'Idée' if sig_type == 'idee' else 'Problème signalé'
    emoji = '💡' if sig_type == 'idee' else '⚠️'

    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 20px; text-align: center;">
            <h1 style="color: white; margin: 0; font-size: 24px;">SWISS ViTa Form</h1>
            <p style="color: rgba(255,255,255,0.85); margin: 5px 0 0 0;">{emoji} {label}</p>
        </div>
        <div style="padding: 30px; background: #f9f9f9;">
            <p>Formateur : <strong>{formateur_nom or '—'}</strong></p>
            <div style="background: white; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 4px solid #c0392b;">
                <pre style="font-family: Arial; white-space: pre-wrap; margin: 0;">{description}</pre>
            </div>
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: bold;">Ouvrir le portail admin</a>
            </div>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """

    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": "info@swissvf.ch", "name": "Vincent"}],
        "subject": f"{emoji} {label} — {formateur_nom or 'Formateur'}",
        "htmlContent": html_content
    }

    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO signalement] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text


@app.route('/send-signalement', methods=['POST'])
def send_signalement():
    try:
        data = request.json or {}
        sig_type = data.get('type', 'materiel')
        description = data.get('description', '')
        formateur_nom = data.get('formateur_nom', '')

        if not description:
            return jsonify({'error': 'Description manquante'}), 400

        success, detail = send_email_signalement(sig_type, description, formateur_nom)
        if success:
            return jsonify({'status': 'sent'})
        else:
            return jsonify({'error': 'Echec envoi email', 'detail': detail}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def send_email_demande_formation(client_nom, type_cours, nb_participants, date_souhaitee, message):
    """Envoyer un email pour une demande de formation depuis le portail client"""
    html_content = f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background: #c0392b; padding: 20px; text-align: center;">
            <h1 style="color: white; margin: 0; font-size: 24px;">SWISS ViTa Form</h1>
            <p style="color: rgba(255,255,255,0.85); margin: 5px 0 0 0;">📋 Nouvelle demande de formation</p>
        </div>
        <div style="padding: 30px; background: #f9f9f9;">
            <div style="background: white; border-radius: 8px; padding: 20px; margin: 20px 0; border-left: 4px solid #c0392b;">
                <table style="width: 100%; border-collapse: collapse;">
                    <tr><td style="padding: 8px 0; color: #888; width: 160px;">Client</td><td style="padding: 8px 0; font-weight: bold;">{client_nom or '—'}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Type de cours</td><td style="padding: 8px 0;">{type_cours or '—'}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Participants estimés</td><td style="padding: 8px 0;">{nb_participants or '—'}</td></tr>
                    <tr><td style="padding: 8px 0; color: #888;">Date souhaitée</td><td style="padding: 8px 0;">{date_souhaitee or '—'}</td></tr>
                </table>
            </div>
            {f'<div style="background: #e6f1fb; border-radius: 8px; padding: 16px; margin: 16px 0;"><strong>Message :</strong><br>{message}</div>' if message else ''}
            <div style="text-align: center; margin: 24px 0;">
                <a href="https://portail.swissvf.ch" style="background: #c0392b; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: bold;">Ouvrir le portail admin</a>
            </div>
        </div>
        <div style="background: #f0f0f0; padding: 16px; text-align: center; font-size: 12px; color: #888;">
            Swiss ViTa Form — Av. Kiener 29, 1400 Yverdon-les-Bains — 078 892 02 63
        </div>
    </div>
    """

    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": "info@swissvf.ch", "name": "Vincent"}],
        "subject": f"📋 Demande de formation — {client_nom or ''}",
        "htmlContent": html_content
    }

    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO demande formation] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text


@app.route('/send-demande-formation', methods=['POST'])
def send_demande_formation():
    try:
        data = request.json or {}
        client_nom = data.get('client_nom', '')
        type_cours = data.get('type_cours', '')
        nb_participants = data.get('nb_participants', '')
        date_souhaitee = data.get('date_souhaitee', '')
        message = data.get('message', '')

        success, detail = send_email_demande_formation(client_nom, type_cours, nb_participants, date_souhaitee, message)
        if success:
            return jsonify({'status': 'sent'})
        else:
            return jsonify({'error': 'Echec envoi email', 'detail': detail}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ==================== KM / DISTANCE ====================

def bareme_km(km_aller_retour, params):
    if km_aller_retour <= 30:
        return params.get('km_bareme_0_30', 21)
    elif km_aller_retour <= 60:
        return params.get('km_bareme_30_60', 45)
    elif km_aller_retour <= 100:
        return params.get('km_bareme_60_100', 70)
    else:
        return params.get('km_bareme_plus_100', 90)


import re

def _normalize_address(address):
    a = address.strip()
    a = re.sub(r'\bRte\b\.?', 'Route', a, flags=re.I)
    a = re.sub(r'\bAv\b\.?', 'Avenue', a, flags=re.I)
    a = re.sub(r'\bCh\b\.?', 'Chemin', a, flags=re.I)
    return a


# OpenRouteService a déménagé : api.openrouteservice.org est fermé depuis l'automne 2026
# (erreur « 410 Gone »). Même clé API, nouvelles adresses sur api.heigit.org.
ORS_GEOCODE = 'https://api.heigit.org/pelias/v1'
ORS_DIRECTIONS = 'https://api.heigit.org/openrouteservice/v2/directions/driving-car'


def geocode_ors(address):
    address = _normalize_address(address)
    # Cherche "rue ..., 1007 Lausanne"
    m = re.match(r'^(.*?)[,\s]+(\d{4})\s+(.+)$', address)

    if m:
        rue, npa, localite = m.group(1).strip(' ,'), m.group(2), m.group(3).strip()
        resp = requests.get(
            ORS_GEOCODE + '/search/structured',
            headers={'Authorization': ORS_API_KEY},
            params={
                'api_key': ORS_API_KEY,
                'address': rue,
                'postalcode': npa,
                'locality': localite,
                'country': 'CH',
                'layers': 'address,street,venue',
                'size': 1,
            },
            timeout=15
        )
        resp.raise_for_status()
        features = resp.json().get('features', [])
        if features:
            props = features[0]['properties']
            npa_trouve = props.get('postalcode')
            if npa_trouve and npa_trouve != npa:
                raise Exception(
                    f"Adresse ambiguë : trouvé {props.get('label')} (NPA {npa_trouve}) "
                    f"au lieu de {npa} {localite}. Saisir les km à la main."
                )
            lon, lat = features[0]['geometry']['coordinates']
            return lon, lat, props.get('label', address)
        # rien trouvé en structuré -> on tente le texte libre ci-dessous

    # Repli : texte libre (lieux sans NPA, ex. "Golf de Payerne")
    resp = requests.get(
        ORS_GEOCODE + '/search',
        headers={'Authorization': ORS_API_KEY},
        params={
            'api_key': ORS_API_KEY, 'text': address, 'size': 1,
            'boundary.country': 'CH',
            'layers': 'address,street,venue,locality,postalcode',
            'focus.point.lon': 6.9, 'focus.point.lat': 46.7
        },
        timeout=15
    )
    resp.raise_for_status()
    features = resp.json().get('features', [])
    if not features:
        raise Exception(f'Adresse introuvable: {address}')
    lon, lat = features[0]['geometry']['coordinates']
    label = features[0]['properties'].get('label', address)
    return lon, lat, label


@app.route('/calculate-distance-km', methods=['POST'])
def calculate_distance_km():
    try:
        data = request.json or {}
        origin = data.get('origin_address')
        destination = data.get('destination_address')
        params = data.get('parametres_rh', {})

        if not origin or not destination:
            return jsonify({'error': 'Adresse manquante'}), 400
        if not ORS_API_KEY:
            return jsonify({'error': 'ORS_API_KEY non configuree sur le serveur'}), 500

        lon1, lat1, label1 = geocode_ors(origin)
        lon2, lat2, label2 = geocode_ors(destination)

        resp = requests.post(
            ORS_DIRECTIONS,
            headers={'Authorization': ORS_API_KEY, 'Content-Type': 'application/json'},
            json={'coordinates': [[lon1, lat1], [lon2, lat2]], 'preference': 'shortest'},
            timeout=15
        )
        resp.raise_for_status()
        route = resp.json()
        summary = route['routes'][0]['summary']
        distance_m = summary['distance']
        duree_min = round(summary.get('duration', 0) / 60)
        km_aller_simple = distance_m / 1000
        km_aller_retour = round(km_aller_simple * 2, 1)

        montant = bareme_km(km_aller_retour, params)

        return jsonify({
            'km_aller_simple': round(km_aller_simple, 1),
            'km_aller_retour': km_aller_retour,
            'montant': montant,
            'duree_min': duree_min,
            'origine_resolue': label1,
            'destination_resolue': label2
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ==================== FICHE DE SALAIRE ====================

@app.route('/generate-fiche-salaire', methods=['POST'])
def generate_fiche_salaire():
    try:
        data = request.json or {}
        for field in ['nom_complet', 'mois', 'annee', 'taux_horaire']:
            if field not in data:
                return jsonify({'error': f'Champ manquant: {field}'}), 400

        xlsx_bytes = fill_fiche_salaire(data)
        pdf_bytes = convert_xlsx_to_pdf(xlsx_bytes)
        pdf_bytes = stamp_logo(pdf_bytes)

        mois_label = MOIS_LABELS.get(int(data['mois']), data['mois'])
        filename = f"Fiche_salaire_{mois_label}_{data['annee']}_{data['nom_complet'].replace(' ', '_')}.pdf"

        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype='application/pdf',
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def send_email_fiche_salaire(formateur_email, formateur_nom, mois_label, annee, pdf_base64, filename):
    if not formateur_email:
        return False, 'email manquant'

    sujet, html_content = build_fiche_salaire_email(formateur_nom, mois_label, annee, formateur_email)

    payload = {
        "sender": {"name": "Swiss ViTa Form", "email": "info@swissvf.ch"},
        "to": [{"email": formateur_email, "name": formateur_nom}],
        "subject": sujet,
        "htmlContent": html_content,
        "attachment": [{"content": pdf_base64, "name": filename}]
    }

    response = requests.post(
        'https://api.brevo.com/v3/smtp/email',
        headers={'api-key': BREVO_API_KEY, 'Content-Type': 'application/json'},
        json=payload
    )
    print(f'[BREVO fiche salaire] status={response.status_code} body={response.text}')
    return response.status_code == 201, response.text


@app.route('/send-fiche-salaire', methods=['POST'])
def send_fiche_salaire():
    try:
        data = request.json or {}
        formateur_email = data.get('formateur_email', '')
        formateur_nom = data.get('formateur_nom', '')
        mois_label = data.get('mois_label', '')
        annee = data.get('annee', '')
        pdf_base64 = data.get('pdf_base64', '')
        filename = data.get('filename', 'Fiche_salaire.pdf')

        if not formateur_email or not pdf_base64:
            return jsonify({'error': 'Email ou PDF manquant'}), 400

        success, detail = send_email_fiche_salaire(formateur_email, formateur_nom, mois_label, annee, pdf_base64, filename)
        if success:
            return jsonify({'status': 'sent'})
        else:
            return jsonify({'error': 'Echec envoi email', 'detail': detail}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
