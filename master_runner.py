# master_runner.py
"""JaegerBot v5 Master Runner (Cron alle 15 Min, mit flock).

Strategien koennen zu verschiedenen Profilen gehoeren (settings: active_strategies[].profile, Standard 'trend';
'geohtf' = Short-Regel mit Tageskanaelen). Ein Profil = eigenes Modell/Features -> eigener Unterprozess.
Reihenfolge wie im Kombi-Backtest: Durchgang 1 Ausstiege ALLER Profile, Durchgang 2 Einstiege, Profil 'trend'
(Long) vor den anderen, innerhalb eines Profils nach Strategie-Schluessel. Ein Coin ist nur einmal belegt
(trade_manager prueft offene Positionen des ganzen Kontos).
"""
import os
import sys
import json
import subprocess
import time

LAUF_START = time.time()   # Zeitbudget des Zwillings (naechster Lauf in 15 min)

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'src'))
PAPIER_KONTO = os.path.join(PROJECT_ROOT, 'artifacts', 'papier', 'konto.json')


def papier_modus(settings):
    """settings.json "echtgeld": {"aktiv": false} -> Papierhandel mit echten Bitget-Kursen (kein Schluessel).
    Fehlt der Eintrag, bleibt es beim Echtgeld-Betrieb. Wird bei jedem Cron-Lauf neu gelesen."""
    return not bool((settings.get('echtgeld') or {}).get('aktiv', True))



def _speicher_frei_mb():
    """MemAvailable in MB (Linux); None, wenn unbekannt (dann keine Bremse)."""
    try:
        with open('/proc/meminfo') as f:
            for z in f:
                if z.startswith('MemAvailable:'):
                    return int(z.split()[1]) // 1024
    except Exception:
        return None
    return None


def _speicher_abwarten(frist, mindest_mb=1000):
    """Zwilling: erst starten, wenn genug Speicher frei ist; hoechstens bis zur Frist (Unix-Zeit) warten."""
    while True:
        frei = _speicher_frei_mb()
        if frei is None or frei >= mindest_mb:
            return True
        if time.time() >= frist:
            return False
        time.sleep(10)

def _optimierung_laeuft(max_alter_h=12):
    """Name des Bots, dessen Optimierung gerade laeuft, sonst None. Sucht in allen Bot-Ordnern neben diesem (bis 3
    Ebenen tief, ohne versteckte Ordner wie .venv) nach frischen Marken ".*_in_progress" -- erkennt so auch neu
    hinzugekommene Bots. Aelter als 12 h = Rest eines abgebrochenen Laufs (z. B. OOM), zaehlt nicht. Laeuft eine
    Optimierung, setzt die Zwillingsrunde aus: Optimierer und Zwillinge sollen den MiniPC nie gleichzeitig belasten."""
    import glob
    import time as _t
    basis = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for muster in ('*', '*/*', '*/*/*'):
        for p in glob.glob(os.path.join(basis, muster, '.*_in_progress')):
            try:
                if _t.time() - os.path.getmtime(p) < max_alter_h * 3600:
                    return os.path.relpath(p, basis).split(os.sep)[0]
            except OSError:
                pass
    return None

def zwilling_modus(settings):
    """Echtgeld mit Papier-Zwilling: "echtgeld": {"aktiv": true, "zwilling": true}. Nach dem Echtgeld-Lauf laufen
    dieselben Profile/Phasen noch einmal auf Papier (artifacts/papier, db_papier), ohne Telegram."""
    return not papier_modus(settings) and (settings.get('echtgeld') or {}).get('zwilling') is True


def start_background(script, log_name):
    path = os.path.join(PROJECT_ROOT, script)
    if not os.path.exists(path):
        return
    os.makedirs(os.path.join(PROJECT_ROOT, 'logs'), exist_ok=True)
    subprocess.Popen([sys.executable, path], stdout=open(os.path.join(PROJECT_ROOT, 'logs', log_name), 'a'),
                     stderr=subprocess.STDOUT)


def load_json(name):
    with open(os.path.join(PROJECT_ROOT, name), 'r', encoding='utf-8') as f:
        return json.load(f)


def melde_umschaltung(papier):
    """Modus merken; bei einem Wechsel einmal per Telegram melden."""
    pfad = os.path.join(PROJECT_ROOT, 'artifacts', 'modus.json')
    neu = 'papier' if papier else 'echtgeld'
    try:
        alt = json.load(open(pfad, encoding='utf-8')).get('modus')
    except (OSError, ValueError):
        alt = None
    if alt == neu:
        return
    os.makedirs(os.path.dirname(pfad), exist_ok=True)
    json.dump({'modus': neu}, open(pfad, 'w', encoding='utf-8'))
    if alt is None:
        return
    text = ("jaegerbot umgeschaltet auf ECHTGELD: ab jetzt echte Orders auf Bitget." if not papier else
            "jaegerbot umgeschaltet auf PAPIER: keine echten Orders mehr. Laufende Echtgeld-Positionen behalten "
            "SL/TP auf Bitget; ihr Zeitausstieg greift erst wieder nach dem Zurueckschalten.")
    print(text)
    try:
        from jaegerbot.utils.telegram import send_message
        tg = load_json('secret.json').get('telegram', {})
        if tg.get('bot_token') and tg.get('chat_id'):
            send_message(tg['bot_token'], tg['chat_id'], text)
    except Exception:
        pass


def profiles_in(strategies):
    names = {s.get('profile', 'trend') for s in strategies if s.get('active', True)}
    return sorted(names, key=lambda p: (p != 'trend', p))


def run_child(profile, phase):
    """Unterprozess: eine Phase fuer alle Strategien eines Profils (JAEGER_PROFILE ist gesetzt)."""
    from jaegerbot.strategy import trade_rules as tr
    from jaegerbot.utils.exchange import Exchange
    from jaegerbot.utils.telegram import send_message
    from jaegerbot.utils.trade_manager import full_trade_cycle, strategy_key
    from jaegerbot.strategy.run import setup_logging, load_config
    assert tr.PROFILE == profile, f"Profil {tr.PROFILE} != {profile}"
    settings = load_json('settings.json')
    live = settings['live_trading_settings']
    # Modus kommt vom Elternprozess (JAEGER_PAPIER) -- er muss zu trade_manager.PAPIER passen; der Zwilling ist ein
    # Papierlauf, obwohl settings.json auf Echtgeld steht
    papier = os.environ.get('JAEGER_PAPIER') == '1' if os.environ.get('JAEGER_PAPIER') in ('0', '1')         else papier_modus(settings)
    zwilling = papier and os.environ.get('JAEGER_ZWILLING') == '1'
    try:
        secrets = load_json('secret.json')
    except FileNotFoundError:
        if not papier:
            raise
        secrets = {}
    telegram = {} if zwilling else secrets.get('telegram', {})
    team = sorted((s for s in live.get('active_strategies', [])
                   if s.get('active', True) and s.get('profile', 'trend') == profile),
                  key=lambda s: strategy_key(s['symbol'], s['timeframe']))
    if papier:
        from jaegerbot.utils.exchange import PapierExchange
        start = float((settings.get('echtgeld') or {}).get('papier_startkapital', 100))
        exchange = PapierExchange(PAPIER_KONTO, start)
        # SL/TP/Liquidation abrechnen und speichern -- auch ohne Position/Signal, damit konto.json jeden Lauf
        # aktualisiert wird (Lebenszeichen fuer das Cockpit)
        exchange.konto.abrechnen()
    else:
        exchange = Exchange(secrets['jaegerbot'][0])
    if not exchange.markets:
        print(f"[{profile}] Fehler: Maerkte nicht geladen.")
        return
    for s in team:
        logger = setup_logging(s['symbol'], s['timeframe'])
        try:
            config = load_config(s['symbol'], s['timeframe'])
            full_trade_cycle(exchange, config, live, telegram, logger, manage_only=(phase == 'ausstiege'))
        except Exception as e:
            logger.critical(f"Fehler ({phase}): {e}", exc_info=True)
            try:
                send_message(telegram.get('bot_token'), telegram.get('chat_id'),
                             f"🚨 jaegerbot[{profile}] {s['symbol']} {s['timeframe']}: Fehler ({phase})\n{e}")
            except Exception:
                pass
    print(f"[{profile}] {phase}: {len(team)} Strategien{' (ZWILLING, Papier)' if zwilling else ' (PAPIER)' if papier else ''}")


def main():
    if len(sys.argv) == 4 and sys.argv[1] == '--child':
        run_child(sys.argv[2], sys.argv[3])
        return
    print("=======================================================")
    print("JaegerBot Master Runner v5 (ANN-Ensembles, Live = Backtest)")
    print("=======================================================")
    start_background('auto_optimizer_scheduler.py', 'auto_optimizer_trigger.log')
    start_background('daily_self_check.py', 'daily_self_check.log')
    settings = load_json('settings.json')
    papier = papier_modus(settings)
    melde_umschaltung(papier)
    if not papier:
        secrets = load_json('secret.json')
        if not secrets.get('jaegerbot'):
            print("Fehler: Kein 'jaegerbot'-Account in secret.json.")
            return
    print(f"Modus: {'PAPIER (keine echten Orders, artifacts/papier/konto.json)' if papier else 'ECHTGELD'}")
    profiles = profiles_in(settings['live_trading_settings'].get('active_strategies', []))
    if not profiles:
        print("Keine aktiven Strategien in settings.json.")
        return
    for phase in ('ausstiege', 'einstiege'):
        for profile in profiles:
            env = {**os.environ, 'JAEGER_PROFILE': profile, 'PYTHONPATH': os.path.join(PROJECT_ROOT, 'src'),
                   'JAEGER_PAPIER': '1' if papier else '0'}
            subprocess.run([sys.executable, os.path.abspath(__file__), '--child', profile, phase],
                           cwd=PROJECT_ROOT, env=env)
    print(f"Lauf fertig: Profile {', '.join(profiles)}.")
    if zwilling_modus(settings):
        # Zwilling nach dem Echtgeld-Lauf: eigene Kindprozesse mit JAEGER_PAPIER=1 -> Papierkonto + db_papier
        print("Zwilling: dieselben Profile auf Papier (artifacts/papier/konto.json), ohne Telegram.")
        # nicht waehrend einer Optimierung, nur bei genug Speicher, und mit Zeitbudget: der naechste Echtgeld-Lauf
        # (gleiche Sperre jaegerbot.lock, alle 15 min) darf nie warten muessen (MiniPC-OOM 09.12.)
        frist = LAUF_START + 11 * 60
        opt = _optimierung_laeuft()
        if opt:
            print(f"Zwilling: Optimierung von {opt} laeuft -- Zwillingsrunde ausgesetzt.")
        for phase in (() if opt else ('ausstiege', 'einstiege')):
            for profile in profiles:
                if time.time() >= frist or not _speicher_abwarten(frist):
                    print(f"Zwilling {profile}/{phase}: Zeitbudget/Speicher erschoepft -- ausgelassen.")
                    continue
                env = {**os.environ, 'JAEGER_PROFILE': profile, 'PYTHONPATH': os.path.join(PROJECT_ROOT, 'src'),
                       'JAEGER_PAPIER': '1', 'JAEGER_ZWILLING': '1'}
                try:
                    subprocess.run([sys.executable, os.path.abspath(__file__), '--child', profile, phase],
                                   cwd=PROJECT_ROOT, env=env, timeout=max(30, min(600, frist - time.time())))
                except Exception as e:
                    print(f"Zwilling {profile}/{phase} Fehler: {e}")
        print("Zwilling fertig.")


if __name__ == '__main__':
    main()
