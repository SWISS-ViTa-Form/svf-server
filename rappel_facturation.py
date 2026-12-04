"""Rappel hebdomadaire (lundi) sur info@swissvf.ch :
- cours terminés sans facture (et frais d'annulation à facturer),
- factures créées mais pas encore envoyées,
- factures en retard de paiement,
- rappels d'échéance BLS en attente de validation.

Déclenché par l'appel quotidien existant (/cron/anniversaires) ou par /cron/facturation
(en-tête X-Cron-Secret ; ?test=1 pour envoyer tout de suite). Une seule fois par semaine :
la semaine du dernier envoi est mémorisée dans la table app_etat ; si le lundi est manqué
(serveur indisponible), le rappel part au premier appel suivant de la même semaine.
Requiert migration_facturation_cours.sql et migration_rappels.sql.
"""
import datetime as dt
import hmac
import html
import os
from zoneinfo import ZoneInfo

import requests
from flask import jsonify, request

import rappels_bls
import materiel_clients

SB_URL = os.environ.get('SUPABASE_URL', 'https://weguamuhrillncibedap.supabase.co').rstrip('/')
TZ = ZoneInfo('Europe/Zurich')
DEST = 'info@swissvf.ch'
CLE_SEMAINE = 'rappel_lundi_semaine'
_memoire = {'semaine': None}


def _h():
    key = os.environ.get('SUPABASE_SERVICE_KEY', '')
    return {'apikey': key, 'Authorization': f'Bearer {key}'}


def _sb(table, params):
    r = requests.get(f'{SB_URL}/rest/v1/{table}', params=params, headers=_h(), timeout=30)
    r.raise_for_status()
    return r.json()


def _semaine(d):
    y, w, _ = d.isocalendar()
    return f'{y}-W{w:02d}'


def _deja_envoye(sem):
    try:
        rows = _sb('app_etat', {'cle': f'eq.{CLE_SEMAINE}', 'select': 'valeur'})
        return bool(rows) and rows[0].get('valeur') == sem
    except Exception:
        return _memoire['semaine'] == sem


def _marquer_envoye(sem):
    _memoire['semaine'] = sem
    try:
        requests.post(f'{SB_URL}/rest/v1/app_etat', json={'cle': CLE_SEMAINE, 'valeur': sem, 'updated_at': dt.datetime.utcnow().isoformat()},
                      headers={**_h(), 'Prefer': 'resolution=merge-duplicates,return=minimal'}, timeout=20)
    except Exception as e:
        print(f'[rappel lundi] mémorisation impossible : {e}')


def _fr(iso):
    s = str(iso or '')[:10]
    return f'{s[8:10]}.{s[5:7]}.{s[0:4]}' if len(s) == 10 else s


def _num(n):
    n = int(n or 0)
    return f'{n // 10000}-{n % 10000:04d}' if n >= 10000 else str(n)


def contenu(aujourdhui):
    cours = _sb('cours', {
        'select': 'id,client_id,type_cours,date_cours,heure_debut,heure_fin,statut,facturation',
        'date_cours': f'lt.{aujourdhui.isoformat()}', 'facture_id': 'is.null',
        'or': '(and(facturation.is.null,statut.is.null),and(facturation.is.null,statut.neq.annulé),facturation.eq.frais_annulation)',
        'order': 'date_cours.asc,heure_debut.asc'})
    brouillons = _sb('documents_commerciaux', {
        'select': 'numero,client_nom,titre', 'type': 'eq.facture', 'statut': 'eq.brouillon', 'order': 'numero.asc',
        # facture préparée à l'avance (date d'émission future, ex. facture groupée en janvier) : rappel seulement à partir de cette date
        'date_emission': f'lte.{aujourdhui.isoformat()}'})
    retards = _sb('documents_commerciaux', {
        'select': 'numero,client_nom,date_echeance,rappel_niveau', 'type': 'eq.facture', 'statut': 'eq.envoye',
        'date_echeance': f'lt.{aujourdhui.isoformat()}', 'order': 'date_echeance.asc'})
    clients = {c['id']: c.get('nom') or '' for c in _sb('clients', {'select': 'id,nom'})} if cours else {}
    try:
        nb_bls = rappels_bls.compter_a_envoyer(aujourdhui)
    except Exception as e:
        print(f'[rappel lundi] BLS ignoré : {e}')
        nb_bls = 0
    groupes = {}
    for c in cours:
        groupes.setdefault((c.get('client_id'), str(c['date_cours'])[:10]), []).append(c)
    return groupes, brouillons, retards, nb_bls, clients


# ---------------------------------------------------------------- rappels de fin d'année
def _li(t):
    return f'<li style="margin-bottom:6px">{t}</li>'


def bloc_annuel(aujourdhui):
    """Liste de choses à faire selon la période de l'année (décembre → juin). Renvoie (titre, html) ou (None, '')."""
    a, m, j = aujourdhui.year, aujourdhui.month, aujourdhui.day
    if m == 12:
        titre = f'📅 Fin d\'année {a} : à préparer'
        items = [
            f'Émettre <b>toutes les factures {a}</b> (cours terminés) et relancer les impayés.',
            'Faire l\'<b>inventaire du matériel au 31.12</b> (onglet Matériel → nouvel inventaire).',
            'Noter le <b>solde BCV au 31.12</b> et télécharger le relevé bancaire de décembre.',
            'Vérifier que toutes les <b>fiches de salaire</b> de l\'année sont générées.',
        ]
    elif m == 1:
        an = a - 1
        titre = f'🗂️ Clôture {an} : à faire en janvier'
        items = [
            f'<b>Avant le 30 janvier</b> : déclaration annuelle des salaires {an} à la caisse AVS (sinon intérêts de retard).',
            f'Remettre à chaque instructeur·trice son <b>certificat de salaire {an}</b> (en janvier).',
            f'Compta → année {an} → <b>📥 Export (Excel + justificatifs)</b> : ranger le ZIP dans Google Drive '
            '« Comptabilité – archives » et en donner une copie à la fiduciaire. <b>À garder 10 ans.</b>',
            f'Ranger aussi : relevé BCV au 31.12.{an}, inventaire du matériel, attestations (assurances, AVS…).',
            'Reporter le <b>solde BCV au 01.01</b> dans la compta de la nouvelle année.',
        ]
    elif m == 2 or (m == 3 and j <= 15):
        an = a - 1
        titre = f'🧾 Déclaration d\'impôt {an} : délai le 15 mars'
        items = [
            f'Déposer la déclaration d\'impôt {an} (VaudTax) <b>au plus tard le 15 mars</b> '
            '(tolérance jusqu\'au 30 juin, prolongation possible en ligne avec e-Délai).',
            'Indépendant·e : joindre les <b>comptes annuels signés</b> (bilan, pertes et profits) '
            'et le questionnaire pour activité indépendante.',
            f'Base : le ZIP « Comptabilité {an} » exporté du portail (journal, compte d\'exploitation, justificatifs).',
        ]
    elif m == 6 and j <= 7:
        an = a - 1
        titre = f'⏳ Déclaration d\'impôt {an} : tolérance jusqu\'au 30 juin'
        items = [f'Si ta déclaration d\'impôt {an} n\'est pas encore déposée : dernier délai sans demande le <b>30 juin</b> '
                 '(sinon demander un délai avec e-Délai).']
    else:
        return None, ''
    corps = (f'<div style="background:#fff6e5;border-left:4px solid #e6a23c;border-radius:8px;padding:12px 16px;margin:14px 0">'
             f'<p style="margin:0 0 8px"><b>{titre}</b></p><ul style="margin:0;padding-left:18px">{"".join(_li(x) for x in items)}</ul>'
             '<p style="margin:8px 0 0;font-size:11px;color:#8a5a00">Rappel automatique de fin d\'année — '
             'à vérifier avec ta fiduciaire selon ta situation.</p></div>')
    return titre, corps


def construire_mail(aujourdhui, groupes, brouillons, retards, nb_bls, clients, dae=(0, '', '')):
    n1, n2, n3 = len(groupes), len(brouillons), len(retards)
    morceaux = [f'{n1} cours à facturer' if n1 else '', f"{n2} facture{'s' if n2 > 1 else ''} à envoyer" if n2 else '',
                f"{n3} en retard" if n3 else '', f"{nb_bls} rappel{'s' if nb_bls > 1 else ''} BLS" if nb_bls else '']
    titre_an, bloc_an = bloc_annuel(aujourdhui)
    if titre_an:
        morceaux.append(titre_an.split(' ', 1)[1].split(' :')[0])
    if dae[0]:
        morceaux.append(dae[1])
    sujet = '🧾 À faire cette semaine : ' + ' · '.join(x for x in morceaux if x)

    def age(date):
        j = (aujourdhui - dt.date.fromisoformat(date)).days
        return f' <span style="color:#c0392b">· il y a {j} jours</span>' if j > 14 else ''

    l1 = ''.join(
        f'<li><b>{html.escape(clients.get(cid) or "Sans client")}</b> — {_fr(date)} <span style="color:#888">('
        + html.escape(', '.join(("frais d'annulation " if c.get('facturation') == 'frais_annulation' else '')
                                + (c.get('type_cours') or '') + ' ' + (c.get('heure_debut') or '') for c in cs))
        + f')</span>{age(date)}</li>'
        for (cid, date), cs in sorted(groupes.items(), key=lambda x: x[0][1]))
    l2 = ''.join(f'<li><b>F-{_num(d["numero"])}</b> — {html.escape(d.get("client_nom") or "")} '
                 f'<span style="color:#888">{html.escape(d.get("titre") or "")}</span></li>' for d in brouillons)
    l3 = ''.join(
        f'<li><b>F-{_num(d["numero"])}</b> — {html.escape(d.get("client_nom") or "")} · échue le {_fr(d.get("date_echeance"))} '
        f'<span style="color:#c0392b">({(aujourdhui - dt.date.fromisoformat(str(d["date_echeance"])[:10])).days} j)</span>'
        + {0: ' — <b>1er rappel à envoyer</b>', 1: ' — 1er rappel envoyé', 2: ' — 2 rappels envoyés'}.get(d.get('rappel_niveau') or 0, '')
        + '</li>' for d in retards)
    corps = ('<div style="font-family:Arial,sans-serif;font-size:14px;color:#222;max-width:600px"><p>Bonjour Vincent,</p>'
             + bloc_an
             + (f'<p><b>🧾 Cours terminés à facturer ({n1})</b></p><ul>{l1}</ul>' if n1 else '')
             + (f'<p><b>✉️ Factures créées mais pas encore envoyées ({n2})</b></p><ul>{l2}</ul>' if n2 else '')
             + (f'<p><b>⏰ Factures en retard de paiement ({n3})</b></p><ul>{l3}</ul>' if n3 else '')
             + dae[2]
             + (f'<p><b>🔔 Rappels d\'échéance BLS à valider : {nb_bls}</b> (onglet Clients &amp; certificats)</p>' if nb_bls else '')
             + '<p style="text-align:center;margin:22px 0"><a href="https://portail.swissvf.ch" style="background:#c0392b;color:#fff;'
               'padding:11px 24px;border-radius:8px;text-decoration:none;font-weight:bold">Ouvrir le portail</a></p>'
             '<p style="color:#999;font-size:11px">Rappel automatique du portail Swiss ViTa Form, une fois par semaine (le lundi).</p></div>')
    return sujet, corps


def envoyer(brevo_key, aujourdhui, forcer=False):
    """Envoie le rappel une fois par semaine (dès le lundi), s'il y a quelque chose à faire."""
    sem = _semaine(aujourdhui)
    if not forcer and _deja_envoye(sem):
        return {'status': 'deja_envoye_cette_semaine'}
    if not os.environ.get('SUPABASE_SERVICE_KEY'):
        return {'status': 'erreur', 'error': 'SUPABASE_SERVICE_KEY manquante'}
    groupes, brouillons, retards, nb_bls, clients = contenu(aujourdhui)
    try:
        dae = materiel_clients.bloc_lundi(aujourdhui)
    except Exception as e:
        print(f'[rappel lundi] matériel clients ignoré : {e}')
        dae = (0, '', '')
    if not (groupes or brouillons or retards or nb_bls or dae[0] or bloc_annuel(aujourdhui)[0]):
        if not forcer:
            _marquer_envoye(sem)
        return {'status': 'rien_a_faire'}
    sujet, corps = construire_mail(aujourdhui, groupes, brouillons, retards, nb_bls, clients, dae)
    m = requests.post('https://api.brevo.com/v3/smtp/email',
                      headers={'api-key': brevo_key, 'Content-Type': 'application/json'},
                      json={'sender': {'name': 'Swiss ViTa Form', 'email': DEST},
                            'to': [{'email': DEST, 'name': 'Swiss ViTa Form'}],
                            'subject': sujet, 'htmlContent': corps}, timeout=20)
    print(f'[BREVO rappel lundi] status={m.status_code} body={m.text[:200]}')
    if m.status_code != 201:
        return {'status': 'erreur', 'error': m.text[:200]}
    if not forcer:
        _marquer_envoye(sem)
    return {'status': 'envoye', 'cours': len(groupes), 'brouillons': len(brouillons), 'retards': len(retards), 'bls': nb_bls}


def envoyer_sans_erreur(brevo_key):
    """Appelé depuis le déclencheur quotidien existant : ne doit jamais le faire échouer."""
    try:
        return envoyer(brevo_key, dt.datetime.now(TZ).date())
    except Exception as e:
        print(f'[rappel lundi] ignoré : {e}')
        return {'status': 'erreur', 'error': str(e)[:200]}


def register_rappel_facturation_routes(app, brevo_key):
    @app.route('/cron/facturation', methods=['GET', 'POST'])
    def cron_facturation():
        secret = os.environ.get('CRON_SECRET', '')
        recu = request.headers.get('X-Cron-Secret', '') or request.args.get('secret', '')
        if not secret:
            return jsonify({'error': 'CRON_SECRET non configuré'}), 503
        if not hmac.compare_digest(recu.encode(), secret.encode()):
            return jsonify({'error': 'non autorisé'}), 401
        try:
            return jsonify(envoyer(brevo_key, dt.datetime.now(TZ).date(), forcer=request.args.get('test') == '1'))
        except Exception as e:
            return jsonify({'error': str(e)[:300]}), 500
