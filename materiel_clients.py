"""Matériel clients (DAE, armoires, trousses) — requiert sql/materiel_clients.sql

Deux formules : « visite » (DAE : rappel hebdomadaire + visite annuelle) et « à distance » (trousses : SVF suit les
dates, le client signale ce qu'il utilise, liste annuelle à contrôler, envois par la poste).

- Chaque semaine (dès le lundi, via le déclencheur quotidien /cron/anniversaires) : mail « contrôle de votre
  défibrillateur » au contact du client OU au responsable de chaque appareil (au choix du client), avec les
  péremptions proches. Si le client a choisi la confirmation : boutons « ✅ Contrôle fait » / « ⚠️ Problème ».
- Les boutons ouvrent une page du serveur (/dae/c/<jeton>) : une page avec un bouton à valider, pour que les
  antivirus qui « visitent » les liens des mails ne confirment pas à la place du client.
- Un problème signalé part tout de suite sur info@swissvf.ch.
- bloc_lundi() ajoute au mail du lundi de Vincent : péremptions, problèmes, contrôles non confirmés,
  visites annuelles et abonnements à facturer.
"""
import datetime as dt
import hmac
import html
import os
import secrets
from zoneinfo import ZoneInfo

import requests
from flask import jsonify, request

SB_URL = os.environ.get('SUPABASE_URL', 'https://weguamuhrillncibedap.supabase.co').rstrip('/')
SERVEUR = os.environ.get('PUBLIC_URL', 'https://svf-server.onrender.com').rstrip('/')
TZ = ZoneInfo('Europe/Zurich')
DEST = 'info@swissvf.ch'
CLE_SEMAINE = 'dae_controle_semaine'
JOURS_ALERTE = 60
_memoire = {'semaine': None}

TYPES = {'dae': 'Défibrillateur', 'armoire': 'Armoire DAE', 'trousse': 'Trousse de secours', 'autre': 'Matériel'}
CHAMPS = [('per_batterie', 'Batterie'), ('per_electrodes', 'Électrodes adulte'), ('per_electrodes_enf', 'Électrodes enfant')]
TYPES_HEBDO = ('dae', 'armoire')   # le contrôle hebdomadaire ne concerne que les défibrillateurs et leurs armoires
CHECKLIST = {
    'dae': ['Le voyant d\'état du défibrillateur est vert / OK (pas de bip, pas de voyant rouge).',
            'Les électrodes sont présentes, l\'emballage est intact et la date est valable.'],
    'armoire': ['L\'armoire est accessible, rien ne gêne devant, la signalétique est visible.',
                'L\'alarme / la porte de l\'armoire fonctionne normalement.'],
    'trousse': ['La trousse est complète, scellée et à sa place.'],
}


# ---------------------------------------------------------------- Supabase
def _h(extra=None):
    key = os.environ.get('SUPABASE_SERVICE_KEY', '')
    return {'apikey': key, 'Authorization': f'Bearer {key}', 'Content-Type': 'application/json', **(extra or {})}


def _sb(table, params):
    r = requests.get(f'{SB_URL}/rest/v1/{table}', params=params, headers=_h(), timeout=30)
    r.raise_for_status()
    return r.json()


def _maj(table, filtre, valeurs):
    r = requests.patch(f'{SB_URL}/rest/v1/{table}', params=filtre, json=valeurs,
                       headers=_h({'Prefer': 'return=representation'}), timeout=20)
    r.raise_for_status()
    return r.json()


def _mail(brevo_key, to, sujet, corps, reply_to=None):
    m = requests.post('https://api.brevo.com/v3/smtp/email',
                      headers={'api-key': brevo_key, 'Content-Type': 'application/json'},
                      json={'sender': {'name': 'Swiss ViTa Form', 'email': DEST}, 'to': to,
                            'replyTo': {'email': reply_to or DEST}, 'subject': sujet, 'htmlContent': corps}, timeout=20)
    print(f'[BREVO dae] {sujet[:50]} status={m.status_code} body={m.text[:150]}')
    return m.status_code == 201


# ---------------------------------------------------------------- outils
def _fr(iso):
    s = str(iso or '')[:10]
    return f'{s[8:10]}.{s[5:7]}.{s[0:4]}' if len(s) == 10 else s


def _e(s):
    return html.escape(str(s or ''))


def semaine(d):
    y, w, _ = d.isocalendar()
    return f'{y}-W{w:02d}'


def nom_appareil(e):
    nom = TYPES.get(e.get('type'), 'Matériel') + (f" {e['modele']}" if e.get('modele') else '')
    return nom + (f" — {e['emplacement']}" if e.get('emplacement') else '')


def echeances(e, aujourdhui, jours=JOURS_ALERTE, articles=()):
    """[(libellé, date ISO, jours restants)] des dates qui expirent dans `jours` jours ou moins (ou déjà passées).
    articles : contenu de l'appareil / de la trousse (dae_articles)."""
    out = []
    dates = [(lib, e.get(champ)) for champ, lib in CHAMPS]
    dates += [(f"{a['article']}" + (f" (×{_qte(a.get('quantite'))})" if _qte(a.get('quantite')) not in ('', '1') else ''), a.get('peremption'))
              for a in articles if a.get('equipement_id') == e.get('id') and not a.get('sans_date')]
    for lib, v in dates:
        if not v:
            continue
        j = (dt.date.fromisoformat(str(v)[:10]) - aujourdhui).days
        if j <= jours:
            out.append((lib, str(v)[:10], j))
    return sorted(out, key=lambda x: x[1])


def _qte(v):
    try:
        f = float(v)
        return str(int(f)) if f == int(f) else str(f)
    except (TypeError, ValueError):
        return ''


def _articles(ids_clients):
    if not ids_clients:
        return []
    return _sb('dae_articles', {'select': '*', 'client_id': f"in.({','.join(ids_clients)})", 'order': 'position.asc'})


def _txt_echeance(lib, iso, j):
    if j < 0:
        return f'<b style="color:#c0392b">{_e(lib)} : périmé depuis le {_fr(iso)}</b>'
    return f'<b style="color:#b86e00">{_e(lib)} : expire le {_fr(iso)}</b> (dans {j} jour{"s" if j > 1 else ""})'


# ---------------------------------------------------------------- mail hebdomadaire au client
def construire_mail_controle(client_nom, appareils, confirmation, aujourdhui, essai=False, articles=(), lien_signalement=None):
    """appareils = [(equipement, jeton)]"""
    types = {e.get('type') for e, _ in appareils}
    points = [p for t in ('dae', 'armoire', 'trousse') if t in types for p in CHECKLIST[t]] or CHECKLIST['dae']
    blocs = []
    for e, jeton in appareils:
        ech = echeances(e, aujourdhui, articles=articles)
        lignes = ''.join(f'<li>{_txt_echeance(*x)}</li>' for x in ech)
        boutons = ''
        if confirmation:
            j = jeton or 'essai'
            boutons = (f'<p style="margin:10px 0 0">'
                       f'<a href="{SERVEUR}/dae/c/{j}?r=ok" style="background:#27ae60;color:#fff;padding:9px 16px;border-radius:7px;'
                       'text-decoration:none;font-weight:bold;display:inline-block;margin:0 6px 6px 0">✅ Contrôle fait, tout est OK</a>'
                       f'<a href="{SERVEUR}/dae/c/{j}?r=probleme" style="background:#e67e22;color:#fff;padding:9px 16px;border-radius:7px;'
                       'text-decoration:none;font-weight:bold;display:inline-block">⚠️ Signaler un problème</a></p>')
        blocs.append(
            '<div style="border:1px solid #e5e5e5;border-radius:10px;padding:12px 14px;margin:10px 0">'
            f'<div style="font-weight:bold">🫀 {_e(nom_appareil(e))}</div>'
            + (f'<div style="font-size:12px;color:#888">N° de série {_e(e["numero_serie"])}</div>' if e.get('numero_serie') else '')
            + (f'<ul style="margin:8px 0 0;padding-left:18px">{lignes}</ul>'
               '<div style="font-size:12px;color:#666;margin-top:4px">Swiss ViTa Form vous contacte pour le remplacement.</div>' if ech else '')
            + boutons + '</div>')
    pluriel = len(appareils) > 1
    sujet = ('[ESSAI] ' if essai else '') + f'🫀 Contrôle hebdomadaire de votre défibrillateur — {client_nom}'
    consigne = ('Après le contrôle, un clic sur le bouton vert suffit' + (' (un par appareil)' if pluriel else '')
                + ' : il garde une trace de vos contrôles.' if confirmation else
                'Pas besoin de répondre si tout est en ordre.')
    corps = (
        '<div style="font-family:Arial,sans-serif;font-size:14px;color:#222;max-width:600px">'
        + ('<p style="background:#fff6e5;padding:8px 12px;border-radius:6px"><b>Mail d\'essai</b> : les boutons '
           'n\'enregistrent rien.</p>' if essai else '')
        + '<p>Bonjour,</p>'
        f'<p>C\'est le moment du <b>contrôle hebdomadaire</b> de {"vos appareils" if pluriel else "votre défibrillateur"} '
        '(30 secondes) :</p>'
        f'<ul style="padding-left:18px">{"".join(f"<li style=margin-bottom:4px>{_e(p)}</li>" for p in points)}</ul>'
        f'<p>{consigne}</p>'
        + ''.join(blocs)
        + '<p style="font-size:13px">Un voyant rouge, un bip, des électrodes utilisées ou un appareil utilisé ? '
          'Signalez-le tout de suite : <a href="mailto:info@swissvf.ch">info@swissvf.ch</a>.</p>'
        + (f'<p style="font-size:13px">Du matériel de vos trousses a été utilisé ? '
           f'<a href="{SERVEUR}/dae/s/{lien_signalement}">Signalez-le ici</a>, nous le remplaçons.</p>' if lien_signalement else '')
        + '<p>Swiss ViTa Form<br><span style="color:#888;font-size:12px">www.swissvf.ch</span></p>'
          '<p style="color:#999;font-size:11px">Rappel automatique du service de suivi Swiss ViTa Form. '
          'Le contrôle visuel hebdomadaire est effectué par l\'exploitant de l\'appareil.</p></div>')
    return sujet, corps


def _destinataires(abo, client, appareils):
    """{email: [appareils]} selon le choix du client."""
    defaut = (abo.get('email_controle') or client.get('contact') or '').strip()
    groupes = {}
    for e in appareils:
        mail = (e.get('responsable_email') or '').strip() if abo.get('destinataire') == 'responsable' else ''
        mail = mail or defaut
        if mail:
            groupes.setdefault(mail.lower(), []).append(e)
    return groupes


def _deja_envoye(sem):
    try:
        rows = _sb('app_etat', {'cle': f'eq.{CLE_SEMAINE}', 'select': 'valeur'})
        return bool(rows) and rows[0].get('valeur') == sem
    except Exception:
        return _memoire['semaine'] == sem


def _marquer(sem):
    _memoire['semaine'] = sem
    try:
        requests.post(f'{SB_URL}/rest/v1/app_etat',
                      json={'cle': CLE_SEMAINE, 'valeur': sem, 'updated_at': dt.datetime.utcnow().isoformat()},
                      headers=_h({'Prefer': 'resolution=merge-duplicates,return=minimal'}), timeout=20)
    except Exception as e:
        print(f'[dae] mémorisation impossible : {e}')


def envoyer_controles(brevo_key, aujourdhui, forcer=False, client_id=None, essai_a=None):
    """Envoie le mail de la semaine. Une ligne dae_controles par appareil et par semaine évite les doublons.
    essai_a : envoie le mail de ce client à cette adresse, sans rien enregistrer."""
    sem = semaine(aujourdhui)
    if not forcer and not client_id and _deja_envoye(sem):
        return {'status': 'deja_envoye_cette_semaine'}
    filtre = {'select': '*', 'actif': 'eq.true'}
    if client_id:
        filtre['client_id'] = f'eq.{client_id}'
    abos = _sb('dae_abonnements', filtre)
    if not abos:
        if not client_id:
            _marquer(sem)
        return {'status': 'aucun_abonnement'}
    ids = ','.join(a['client_id'] for a in abos)
    clients = {c['id']: c for c in _sb('clients', {'select': 'id,nom,contact', 'id': f'in.({ids})'})}
    equip = _sb('dae_equipements', {'select': '*', 'actif': 'eq.true', 'client_id': f'in.({ids})', 'order': 'created_at.asc'})
    articles = _articles([a['client_id'] for a in abos])
    envoyes, erreurs = 0, []
    for abo in abos:
        client = clients.get(abo['client_id']) or {}
        tout = [e for e in equip if e['client_id'] == abo['client_id']]
        appareils = [e for e in tout if e.get('type') in TYPES_HEBDO]
        if not appareils:
            continue  # pas de défibrillateur : pas de rappel hebdomadaire (formule à distance)
        lien = abo.get('jeton_signalement') if any(e.get('type') not in TYPES_HEBDO for e in tout) else None
        confirmation = abo.get('confirmation') is not False
        if essai_a:
            sujet, corps = construire_mail_controle(client.get('nom') or '', [(e, None) for e in appareils],
                                                    confirmation, aujourdhui, essai=True, articles=articles, lien_signalement=lien)
            if _mail(brevo_key, [{'email': essai_a}], sujet, corps):
                envoyes += 1
            else:
                erreurs.append(client.get('nom'))
            continue
        groupes = _destinataires(abo, client, appareils)
        if not groupes:
            erreurs.append(f"{client.get('nom')} : aucune adresse email")
            continue
        for mail, apps in groupes.items():
            lignes = [{'equipement_id': e['id'], 'client_id': e['client_id'], 'semaine': sem, 'envoye_a': mail,
                       'jeton': secrets.token_urlsafe(24) if confirmation else None} for e in apps]
            r = requests.post(f'{SB_URL}/rest/v1/dae_controles', params={'on_conflict': 'equipement_id,semaine'}, json=lignes,
                              headers=_h({'Prefer': 'resolution=ignore-duplicates,return=representation'}), timeout=20)
            r.raise_for_status()
            nouveaux = {x['equipement_id']: x for x in r.json()}
            a_envoyer = [(e, nouveaux[e['id']].get('jeton')) for e in apps if e['id'] in nouveaux]
            if not a_envoyer:
                continue  # déjà envoyé cette semaine
            sujet, corps = construire_mail_controle(client.get('nom') or '', a_envoyer, confirmation, aujourdhui,
                                                    articles=articles, lien_signalement=lien)
            if _mail(brevo_key, [{'email': mail}], sujet, corps):
                envoyes += 1
            else:
                erreurs.append(f"{client.get('nom')} → {mail}")
                # on efface les lignes : le mail repartira au prochain appel
                requests.delete(f'{SB_URL}/rest/v1/dae_controles',
                                params={'id': f"in.({','.join(x['id'] for x in nouveaux.values())})"}, headers=_h(), timeout=20)
    if not forcer and not client_id and not essai_a and not any('→' in x for x in erreurs):
        _marquer(sem)
    return {'status': 'ok', 'mails': envoyes, 'erreurs': erreurs}


def _anniversaire(debut, annee):
    d = dt.date.fromisoformat(str(debut)[:10])
    return dt.date(annee, d.month, min(d.day, 28))


def _contenu_html(equip, articles, champ_manquant=False, champ_utilise=False):
    """Liste du matériel par trousse / appareil, avec un champ quantité si demandé."""
    blocs = []
    for e in equip:
        arts = [a for a in articles if a['equipement_id'] == e['id']]
        if not arts:
            continue
        lignes = ''
        for a in arts:
            date = 'sans date' if a.get('sans_date') else (f"exp. {_fr(a.get('peremption'))}" if a.get('peremption') else '')
            champ = ''
            if champ_manquant or champ_utilise:
                champ = (f'<input type="number" name="q_{a["id"]}" min="0" max="999" value="0" inputmode="numeric" '
                         'style="width:64px;padding:6px;border:1px solid #ccc;border-radius:6px;font-size:15px">')
            lignes += (f'<tr><td style="padding:6px 4px;border-bottom:1px solid #eee">{_e(a["article"])}'
                       f'<div style="font-size:11px;color:#888">{date}</div></td>'
                       f'<td style="padding:6px 4px;border-bottom:1px solid #eee;text-align:center">{_qte(a.get("quantite"))}</td>'
                       + (f'<td style="padding:6px 4px;border-bottom:1px solid #eee;text-align:right">{champ}</td>' if champ else '') + '</tr>')
        entete = ('<th style="text-align:right;font-size:11px;color:#888">' + ('Manquant' if champ_manquant else 'Utilisé') + '</th>') if (champ_manquant or champ_utilise) else ''
        blocs.append(f'<div style="margin:12px 0"><div style="font-weight:bold">{TYPES.get(e.get("type"), "Matériel")}'
                     f'{(" " + _e(e["modele"])) if e.get("modele") else ""}{(" — " + _e(e["emplacement"])) if e.get("emplacement") else ""}</div>'
                     '<table style="width:100%;border-collapse:collapse;font-size:14px;margin-top:4px">'
                     f'<tr><th style="text-align:left;font-size:11px;color:#888">Article</th><th style="font-size:11px;color:#888">Qté</th>{entete}</tr>'
                     f'{lignes}</table></div>')
    return ''.join(blocs)


def envoyer_inventaires(brevo_key, aujourdhui, client_id=None):
    """Formule à distance : une fois par an (à la date anniversaire de l'abonnement), la liste du matériel à contrôler."""
    filtre = {'select': '*', 'actif': 'eq.true'}
    if client_id:
        filtre['client_id'] = f'eq.{client_id}'
    else:
        filtre['formule'] = 'eq.distance'
    abos = _sb('dae_abonnements', filtre)
    if not abos:
        return {'status': 'ok', 'mails': 0}
    ids = [a['client_id'] for a in abos]
    clients = {c['id']: c for c in _sb('clients', {'select': 'id,nom,contact', 'id': f"in.({','.join(ids)})"})}
    deja = {(i['client_id'], i['annee']): i for i in _sb('dae_inventaires', {'select': '*', 'client_id': f"in.({','.join(ids)})"})}
    equip = _sb('dae_equipements', {'select': '*', 'actif': 'eq.true', 'client_id': f"in.({','.join(ids)})", 'order': 'created_at.asc'})
    articles = _articles(ids)
    envoyes, erreurs = 0, []
    for a in abos:
        cid, client = a['client_id'], clients.get(a['client_id']) or {}
        if not client_id:
            if not a.get('debut') or aujourdhui < _anniversaire(a['debut'], aujourdhui.year) or (cid, aujourdhui.year) in deja:
                continue
        if not any(x['client_id'] == cid for x in articles):
            continue
        mail = (a.get('email_controle') or client.get('contact') or '').strip()
        if not mail:
            erreurs.append(f"{client.get('nom')} : aucune adresse email")
            continue
        inv = deja.get((cid, aujourdhui.year))
        if not inv:
            r = requests.post(f'{SB_URL}/rest/v1/dae_inventaires', json={'client_id': cid, 'annee': aujourdhui.year, 'envoye_a': mail},
                              headers=_h({'Prefer': 'return=representation'}), timeout=20)
            r.raise_for_status()
            inv = r.json()[0]
        liste = _contenu_html([e for e in equip if e['client_id'] == cid], articles)
        corps = ('<div style="font-family:Arial,sans-serif;font-size:14px;color:#222;max-width:600px">'
                 '<p>Bonjour,</p><p>Comme chaque année, voici la <b>liste du matériel de premiers secours</b> que Swiss ViTa Form '
                 'suit pour vous. Merci de vérifier qu\'il ne manque rien (5 minutes) :</p>'
                 f'{liste}'
                 f'<p style="margin:18px 0"><a href="{SERVEUR}/dae/i/{inv["jeton"]}" style="background:#27ae60;color:#fff;padding:11px 18px;'
                 'border-radius:8px;text-decoration:none;font-weight:bold;display:inline-block">Répondre : tout est complet / il manque…</a></p>'
                 '<p>Ce qui manque vous est envoyé par la poste. Les articles bientôt périmés sont remplacés automatiquement.</p>'
                 '<p>Swiss ViTa Form<br><span style="color:#888;font-size:12px">www.swissvf.ch</span></p></div>')
        if _mail(brevo_key, [{'email': mail}], f'🧰 Contrôle annuel de votre matériel de premiers secours — {client.get("nom") or ""}', corps):
            envoyes += 1
        else:
            erreurs.append(f"{client.get('nom')} → {mail}")
    return {'status': 'ok', 'mails': envoyes, 'erreurs': erreurs}


def envoyer_sans_erreur(brevo_key):
    res = {}
    try:
        res['controles'] = envoyer_controles(brevo_key, dt.datetime.now(TZ).date())
    except Exception as e:
        print(f'[dae] contrôle hebdomadaire ignoré : {e}')
        res['controles'] = {'status': 'erreur', 'error': str(e)[:200]}
    try:
        res['inventaires'] = envoyer_inventaires(brevo_key, dt.datetime.now(TZ).date())
    except Exception as e:
        print(f'[dae] liste annuelle ignorée : {e}')
        res['inventaires'] = {'status': 'erreur', 'error': str(e)[:200]}
    return res


# ---------------------------------------------------------------- bloc du mail du lundi (Vincent)
def _ajouter_mois(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return dt.date(y, m, min(d.day, 28))


def bloc_lundi(aujourdhui):
    """Renvoie (nombre de points, résumé pour le sujet, html)."""
    abos = _sb('dae_abonnements', {'select': '*', 'actif': 'eq.true'})
    if not abos:
        return 0, '', ''
    ids = ','.join(a['client_id'] for a in abos)
    clients = {c['id']: c.get('nom') or '' for c in _sb('clients', {'select': 'id,nom', 'id': f'in.({ids})'})}
    equip = _sb('dae_equipements', {'select': '*', 'actif': 'eq.true', 'client_id': f'in.({ids})'})
    depuis = (aujourdhui - dt.timedelta(days=35)).isoformat()
    ctrl = _sb('dae_controles', {'select': 'equipement_id,client_id,semaine,resultat,remarque,traite,repondu_le,envoye_le',
                                 'client_id': f'in.({ids})', 'or': f'(envoye_le.gte.{depuis},and(resultat.eq.probleme,traite.eq.false))',
                                 'order': 'envoye_le.desc'})
    ctrl.sort(key=lambda c: c.get('semaine') or '', reverse=True)
    visites = _sb('dae_visites', {'select': 'client_id,date_visite,statut,mode', 'client_id': f'in.({ids})', 'order': 'date_visite.desc'})
    articles = _articles([a['client_id'] for a in abos])
    sig = _sb('dae_signalements', {'select': '*', 'client_id': f'in.({ids})', 'traite': 'eq.false', 'order': 'cree_le.asc'})
    invs = _sb('dae_inventaires', {'select': '*', 'client_id': f'in.({ids})', 'annee': f'eq.{aujourdhui.year}'})
    noms = {e['id']: nom_appareil(e) for e in equip}

    per = []
    for e in equip:
        for lib, iso, j in echeances(e, aujourdhui, articles=articles):
            per.append((iso, f'<b>{_e(clients.get(e["client_id"]))}</b> — {_e(nom_appareil(e))} : {_txt_echeance(lib, iso, j)}'))
    per.sort()

    prob = [f'<b>{_e(clients.get(c["client_id"]))}</b> — {_e(noms.get(c["equipement_id"], "appareil"))} '
            f'({_fr(c.get("repondu_le"))}) : {_e(c.get("remarque") or "sans précision")}'
            for c in ctrl if c.get('resultat') == 'probleme' and not c.get('traite')]

    silence = []
    conf = {a['client_id'] for a in abos if a.get('confirmation') is not False}
    for e in equip:
        if e['client_id'] not in conf:
            continue
        der = [c for c in ctrl if c['equipement_id'] == e['id']][:3]
        if len(der) == 3 and all(not c.get('resultat') for c in der):
            silence.append(f'<b>{_e(clients.get(e["client_id"]))}</b> — {_e(nom_appareil(e))} : aucune confirmation depuis 3 semaines')

    envoyer = [f'<b>{_e(clients.get(x["client_id"]))}</b> — '
               + ('matériel utilisé' if x['type'] == 'utilise' else 'manquant au contrôle annuel')
               + f' ({_fr(x.get("cree_le"))}) : '
               + _e(', '.join(f"{_qte(a.get('quantite'))}× {a.get('article')}" for a in (x.get('articles') or [])) or x.get('remarque') or '—')
               for x in sig]
    for i in invs:
        if not i.get('repondu_le') and (aujourdhui - dt.date.fromisoformat(str(i['envoye_le'])[:10])).days >= 21:
            envoyer.append(f'<b>{_e(clients.get(i["client_id"]))}</b> : pas de réponse à la liste annuelle '
                           f'(envoyée le {_fr(i["envoye_le"])}) — relancer')

    vis, fact = [], []
    horizon = aujourdhui + dt.timedelta(days=30)
    for a in abos:
        cid, nom = a['client_id'], _e(clients.get(a['client_id']))
        if not any(e['client_id'] == cid for e in equip):
            continue
        prevues = [v for v in visites if v['client_id'] == cid and v['statut'] == 'prevue'
                   and str(v['date_visite']) >= aujourdhui.isoformat()]
        faites = [v for v in visites if v['client_id'] == cid and v['statut'] == 'faite' and v.get('mode', 'visite') == 'visite']
        if a.get('formule') == 'distance':
            pass  # pas de visite sur place : la liste annuelle part toute seule
        elif prevues:
            d = dt.date.fromisoformat(str(prevues[-1]['date_visite'])[:10])
            if d <= aujourdhui + dt.timedelta(days=14):
                vis.append(f'<b>{nom}</b> : visite prévue le {_fr(d.isoformat())}')
        else:
            base = (dt.date.fromisoformat(str(faites[0]['date_visite'])[:10]) if faites
                    else dt.date.fromisoformat(str(a['debut'])[:10]) if a.get('debut') else None)
            if base and _ajouter_mois(base, 11) <= aujourdhui:
                vis.append(f'<b>{nom}</b> : visite annuelle à planifier'
                           + (f' (dernière le {_fr(base.isoformat())})' if faites else ''))
        fin = a.get('facture_jusqu_au')
        if not fin or dt.date.fromisoformat(str(fin)[:10]) <= horizon:
            fact.append(f'<b>{nom}</b> : abonnement à facturer'
                        + (f' (réglé jusqu\'au {_fr(fin)})' if fin else ''))

    sections = [('⚠️ Problèmes signalés', prob), ('📦 Matériel à envoyer', envoyer), ('⏳ Péremptions (60 jours)', [x for _, x in per]),
                ('🔕 Contrôles non confirmés', silence), ('🔧 Visites', vis), ('🧾 Abonnements à facturer', fact)]
    n = sum(len(x) for _, x in sections)
    if not n:
        return 0, '', ''
    corps = ('<div style="background:#fdeeee;border-left:4px solid #c0392b;border-radius:8px;padding:12px 16px;margin:14px 0">'
             '<p style="margin:0 0 6px"><b>🫀 Matériel clients</b> (onglet 🫀 DAE clients)</p>'
             + ''.join(f'<p style="margin:8px 0 2px"><b>{t} ({len(x)})</b></p><ul style="margin:0;padding-left:18px">'
                       + ''.join(f'<li style="margin-bottom:4px">{l}</li>' for l in x) + '</ul>'
                       for t, x in sections if x) + '</div>')
    morceaux = [f'{len(prob)} problème{"s" if len(prob) > 1 else ""} DAE' if prob else '',
                f'{len(envoyer)} envoi{"s" if len(envoyer) > 1 else ""} de matériel' if envoyer else '',
                f'{len(per)} péremption{"s" if len(per) > 1 else ""}' if per else '',
                f'{len(vis)} visite{"s" if len(vis) > 1 else ""} DAE' if vis else '']
    return n, ' · '.join(x for x in morceaux if x) or 'matériel clients', corps


# ---------------------------------------------------------------- page de confirmation (lien du mail)
def _page(titre, contenu, couleur='#c0392b'):
    return ('<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{_e(titre)}</title></head><body style="font-family:Arial,sans-serif;background:#f6f6f4;margin:0;padding:24px">'
            '<div style="max-width:480px;margin:0 auto;background:#fff;border-radius:14px;padding:24px;box-shadow:0 2px 10px rgba(0,0,0,.08)">'
            f'<div style="font-weight:bold;color:{couleur};font-size:13px;letter-spacing:.5px">SWISS ViTa Form</div>'
            f'<h2 style="margin:8px 0 14px;font-size:20px">{titre}</h2>{contenu}</div></body></html>')


def _lire_quantites(form, articles):
    """[{article_id, equipement_id, article, quantite}] pour les champs q_<id> > 0 du formulaire."""
    out = []
    for a in articles:
        try:
            q = float(str(form.get(f'q_{a["id"]}', '0')).replace(',', '.') or 0)
        except ValueError:
            q = 0
        if 0 < q < 1000:
            out.append({'article_id': a['id'], 'equipement_id': a['equipement_id'], 'article': a['article'], 'quantite': q})
    return out


def enregistrer_signalement(brevo_key, client_id, type_, items, remarque, par):
    """Matériel utilisé (ou manquant au contrôle annuel) : on l'enregistre et on prévient SVF."""
    requests.post(f'{SB_URL}/rest/v1/dae_signalements', headers=_h({'Prefer': 'return=minimal'}), timeout=20,
                  json={'client_id': client_id, 'type': type_, 'articles': items, 'remarque': remarque or None,
                        'signale_par': (par or '')[:200] or None}).raise_for_status()
    cl = (_sb('clients', {'select': 'nom', 'id': f'eq.{client_id}'}) or [{}])[0]
    li = ''.join(f"<li>{_qte(x['quantite'])} × {_e(x['article'])}</li>" for x in items)
    _mail(brevo_key, [{'email': DEST, 'name': 'Swiss ViTa Form'}],
          f"📦 Matériel à envoyer — {cl.get('nom') or ''} ({'utilisé' if type_ == 'utilise' else 'manquant'})",
          '<div style="font-family:Arial,sans-serif;font-size:14px">'
          f"<p><b>{_e(cl.get('nom'))}</b> signale du matériel {'utilisé' if type_ == 'utilise' else 'manquant (contrôle annuel)'} :</p>"
          f"<ul>{li or '<li>—</li>'}</ul>" + (f'<p>Remarque : <em>{_e(remarque)}</em></p>' if remarque else '')
          + f"<p>Par : {_e(par or '—')}</p><p>Onglet 🫀 DAE clients → 📦 Envoi pour préparer l'envoi et la facture.</p></div>")


def _form_quantites(titre_q, liste_html, bouton, avec_complet=False):
    return ('<form method="post">' + liste_html
            + '<label style="font-size:14px;display:block;margin-top:10px">Remarque (facultatif)</label>'
              '<textarea name="remarque" rows="2" style="width:100%;box-sizing:border-box;margin:6px 0 10px;padding:8px;border:1px solid #ccc;border-radius:8px"></textarea>'
              '<label style="font-size:14px;display:block">Votre nom</label>'
              '<input name="nom" style="width:100%;box-sizing:border-box;margin:6px 0 14px;padding:8px;border:1px solid #ccc;border-radius:8px">'
            + (('<button name="action" value="complet" style="width:100%;background:#27ae60;color:#fff;border:0;border-radius:10px;padding:13px;'
                'font-size:16px;font-weight:bold;margin-bottom:8px">✅ Tout est complet</button>') if avec_complet else '')
            + f'<button name="action" value="envoyer" style="width:100%;background:#c0392b;color:#fff;border:0;border-radius:10px;padding:13px;'
              f'font-size:16px;font-weight:bold">{bouton}</button></form>')


def register_materiel_clients_routes(app, brevo_key):

    def _client_contenu(cid):
        equip = _sb('dae_equipements', {'select': '*', 'actif': 'eq.true', 'client_id': f'eq.{cid}', 'order': 'created_at.asc'})
        return equip, _articles([cid])

    @app.route('/dae/s/<jeton>', methods=['GET', 'POST'])
    def dae_signaler_lien(jeton):
        abo = (_sb('dae_abonnements', {'select': 'client_id,actif', 'jeton_signalement': f'eq.{jeton}'}) or [None])[0]
        if not abo or not abo.get('actif'):
            return _page('Lien non valable', '<p>Ce lien n\'est plus valable. Contact : <a href="mailto:info@swissvf.ch">info@swissvf.ch</a></p>'), 404
        equip, articles = _client_contenu(abo['client_id'])
        if request.method == 'POST':
            items = _lire_quantites(request.form, articles)
            rem = (request.form.get('remarque') or '').strip()[:1000]
            if not items and not rem:
                return _page('Rien à signaler ?', '<p>Indiquez la quantité utilisée d\'au moins un article (ou une remarque).</p>'
                             '<p><a href="">← Retour</a></p>')
            enregistrer_signalement(brevo_key, abo['client_id'], 'utilise', items, rem, request.form.get('nom'))
            return _page('Merci, c\'est noté', '<p>Swiss ViTa Form vous envoie le matériel de remplacement.</p>', '#27ae60')
        liste = _contenu_html(equip, articles, champ_utilise=True) or '<p>Aucun article enregistré : décrivez ce qui a été utilisé dans la remarque.</p>'
        return _page('Signaler du matériel utilisé', '<p style="font-size:14px">Indiquez la quantité utilisée, nous la remplaçons.</p>'
                     + _form_quantites('Utilisé', liste, '📦 Envoyer'))

    @app.route('/dae/i/<jeton>', methods=['GET', 'POST'])
    def dae_inventaire(jeton):
        inv = (_sb('dae_inventaires', {'select': '*', 'jeton': f'eq.{jeton}'}) or [None])[0]
        if not inv:
            return _page('Lien non valable', '<p>Ce lien n\'est plus valable. Contact : <a href="mailto:info@swissvf.ch">info@swissvf.ch</a></p>'), 404
        equip, articles = _client_contenu(inv['client_id'])
        if request.method == 'POST':
            items = _lire_quantites(request.form, articles)
            rem = (request.form.get('remarque') or '').strip()[:1000]
            complet = request.form.get('action') == 'complet' and not items
            _maj('dae_inventaires', {'id': f'eq.{inv["id"]}'}, {'repondu_le': dt.datetime.now(dt.timezone.utc).isoformat(),
                                                             'resultat': 'complet' if complet else 'manquant'})
            if not complet:
                enregistrer_signalement(brevo_key, inv['client_id'], 'manquant', items, rem, request.form.get('nom'))
                return _page('Merci, c\'est noté', '<p>Le matériel manquant vous est envoyé par la poste.</p>', '#27ae60')
            if rem:
                enregistrer_signalement(brevo_key, inv['client_id'], 'manquant', [], rem, request.form.get('nom'))
            return _page('✅ Merci !', '<p>Contrôle annuel enregistré : tout est complet.</p>', '#27ae60')
        deja = f'<p style="background:#eef7e8;padding:8px;border-radius:6px">Déjà répondu le {_fr(inv["repondu_le"])}. Vous pouvez répondre à nouveau.</p>' if inv.get('repondu_le') else ''
        return _page(f'Contrôle annuel {inv["annee"]}', deja + '<p style="font-size:14px">Vérifiez votre matériel. '
                     'S\'il manque quelque chose, indiquez la quantité manquante.</p>'
                     + _form_quantites('Manquant', _contenu_html(equip, articles, champ_manquant=True), '📦 Envoyer la liste des manquants', avec_complet=True))

    @app.route('/dae/signaler', methods=['POST'])
    def dae_signaler_portail():
        import auth_routes
        j = auth_routes.lire_jeton()
        if not j or j.get('app_role') != 'client':
            return jsonify({'error': 'réservé aux clients connectés'}), 403
        data = request.get_json(silent=True) or {}
        cid = j.get('uid')
        _, articles = _client_contenu(cid)
        form = {f"q_{x.get('article_id')}": x.get('quantite') for x in data.get('articles') or []}
        items = _lire_quantites(form, articles)
        rem = str(data.get('remarque') or '').strip()[:1000]
        if not items and not rem:
            return jsonify({'error': 'rien à signaler'}), 400
        enregistrer_signalement(brevo_key, cid, 'utilise', items, rem, data.get('nom'))
        return jsonify({'status': 'ok'})

    @app.route('/dae/inventaire', methods=['POST'])
    def dae_inventaire_maintenant():
        import auth_routes
        j = auth_routes.lire_jeton()
        if not j or j.get('app_role') != 'admin':
            return jsonify({'error': 'réservé à l\'administration'}), 403
        cid = (request.get_json(silent=True) or {}).get('client_id')
        if not cid:
            return jsonify({'error': 'client manquant'}), 400
        try:
            return jsonify(envoyer_inventaires(brevo_key, dt.datetime.now(TZ).date(), client_id=cid))
        except Exception as e:
            return jsonify({'error': str(e)[:300]}), 500

    @app.route('/dae/c/<jeton>', methods=['GET', 'POST'])
    def dae_controle(jeton):
        r = request.values.get('r', 'ok')
        r = r if r in ('ok', 'probleme') else 'ok'
        if jeton == 'essai':
            return _page('Mail d\'essai', '<p>Ce lien vient d\'un mail d\'essai : rien n\'est enregistré.</p>')
        try:
            rows = _sb('dae_controles', {'select': '*', 'jeton': f'eq.{jeton}'})
        except Exception:
            return _page('Service momentanément indisponible', '<p>Merci de réessayer dans quelques minutes.</p>'), 503
        if not rows:
            return _page('Lien non valable', '<p>Ce lien n\'est plus valable. En cas de question : '
                         '<a href="mailto:info@swissvf.ch">info@swissvf.ch</a></p>'), 404
        c = rows[0]
        e = (_sb('dae_equipements', {'select': '*', 'id': f'eq.{c["equipement_id"]}'}) or [{}])[0]
        cl = (_sb('clients', {'select': 'nom', 'id': f'eq.{c["client_id"]}'}) or [{}])[0]
        app_txt = f'<p style="color:#555">🫀 <b>{_e(nom_appareil(e))}</b><br><span style="font-size:13px">{_e(cl.get("nom"))} · semaine {_e(c["semaine"])}</span></p>'

        if request.method == 'POST':
            remarque = (request.form.get('remarque') or '').strip()[:1000]
            if r == 'probleme' and not remarque:
                remarque = 'Problème signalé (sans précision)'
            if c.get('resultat') == 'probleme' and r == 'ok' and not c.get('traite'):
                return _page('Problème déjà signalé', app_txt + '<p>Un problème est déjà signalé pour cette semaine : '
                             'Swiss ViTa Form vous recontacte.</p>')
            _maj('dae_controles', {'id': f'eq.{c["id"]}'},
                 {'resultat': r, 'remarque': remarque or None, 'repondu_le': dt.datetime.now(dt.timezone.utc).isoformat(),
                  'traite': False})
            if r == 'probleme':
                _mail(brevo_key, [{'email': DEST, 'name': 'Swiss ViTa Form'}],
                      f'⚠️ Problème DAE signalé — {cl.get("nom") or ""}',
                      '<div style="font-family:Arial,sans-serif;font-size:14px">'
                      f'<p><b>{_e(cl.get("nom"))}</b> signale un problème sur :</p>{app_txt}'
                      f'<p style="background:#fff6e5;padding:10px;border-radius:6px">{_e(remarque)}</p>'
                      f'<p>Signalé par : {_e(c.get("envoye_a"))}</p>'
                      '<p><a href="https://portail.swissvf.ch">Ouvrir le portail</a> (onglet 🫀 DAE clients)</p></div>',
                      reply_to=c.get('envoye_a'))
                return _page('Merci, c\'est transmis', app_txt + '<p>Swiss ViTa Form a reçu votre signalement et vous '
                             'recontacte rapidement.</p><p style="font-size:13px;color:#888">Urgence vitale : 144.</p>', '#e67e22')
            return _page('✅ Merci, contrôle enregistré', app_txt + '<p>Votre contrôle de la semaine est noté. À la semaine prochaine !</p>', '#27ae60')

        # GET : on affiche un bouton (les antivirus de messagerie ouvrent les liens sans cliquer)
        if c.get('resultat') == 'ok' and r == 'ok':
            return _page('✅ Déjà enregistré', app_txt + f'<p>Ce contrôle est déjà confirmé ({_fr(c.get("repondu_le"))}). Merci !</p>', '#27ae60')
        if r == 'probleme':
            form = ('<form method="post"><input type="hidden" name="r" value="probleme">'
                    '<label style="font-size:14px">Que se passe-t-il ?</label>'
                    '<textarea name="remarque" rows="4" required style="width:100%;box-sizing:border-box;margin:6px 0 12px;padding:10px;'
                    'border:1px solid #ccc;border-radius:8px;font-size:15px" placeholder="Ex. voyant rouge, bip, électrodes utilisées…"></textarea>'
                    '<button style="width:100%;background:#e67e22;color:#fff;border:0;border-radius:10px;padding:14px;font-size:16px;'
                    'font-weight:bold">⚠️ Envoyer le signalement</button></form>')
            return _page('Signaler un problème', app_txt + form, '#e67e22')
        form = ('<form method="post"><input type="hidden" name="r" value="ok">'
                '<p>J\'ai fait le contrôle : voyant OK, électrodes en place et valables, appareil accessible.</p>'
                '<button style="width:100%;background:#27ae60;color:#fff;border:0;border-radius:10px;padding:14px;font-size:16px;'
                'font-weight:bold">✅ Confirmer le contrôle</button></form>'
                f'<p style="font-size:13px;margin-top:14px">Un souci ? <a href="?r=probleme">Signaler un problème</a></p>')
        return _page('Contrôle hebdomadaire', app_txt + form, '#27ae60')

    @app.route('/dae/essai', methods=['POST'])
    def dae_essai():
        import auth_routes
        j = auth_routes.lire_jeton()
        if not j or j.get('app_role') != 'admin':
            return jsonify({'error': 'réservé à l\'administration'}), 403
        cid = (request.get_json(silent=True) or {}).get('client_id')
        if not cid:
            return jsonify({'error': 'client manquant'}), 400
        try:
            return jsonify(envoyer_controles(brevo_key, dt.datetime.now(TZ).date(), client_id=cid, essai_a=DEST))
        except Exception as e:
            return jsonify({'error': str(e)[:300]}), 500

    @app.route('/cron/dae', methods=['GET', 'POST'])
    def cron_dae():
        secret = os.environ.get('CRON_SECRET', '')
        recu = request.headers.get('X-Cron-Secret', '') or request.args.get('secret', '')
        if not secret:
            return jsonify({'error': 'CRON_SECRET non configuré'}), 503
        if not hmac.compare_digest(recu.encode(), secret.encode()):
            return jsonify({'error': 'non autorisé'}), 401
        try:
            return jsonify(envoyer_controles(brevo_key, dt.datetime.now(TZ).date(), forcer=request.args.get('test') == '1'))
        except Exception as e:
            return jsonify({'error': str(e)[:300]}), 500
