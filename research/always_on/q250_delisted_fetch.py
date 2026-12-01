"""Q250 (S11 prep): Tiingo daily prices for the clean delisted tickers in research-data/sec_exit_tickers.csv.
Free tier: <=45 symbols per hourly run (500 symbols/month shared with the agent; meter tiingo_meter.record).
Accept a series only if its last price is within 3 months of the last SEC filing month (old tickers get reused);
otherwise keep it as <file>.reject with the reason. Data truncated at 2022-12-31 (holdout never downloaded).
Usage: python research/always_on/q250_delisted_fetch.py [max_symbols=45]"""
import os, sys, io, urllib.request, urllib.error, pandas as pd
sys.path.insert(0, os.path.dirname(__file__))
import tiingo_fetch as tf  # token, meter, honest request
D = '/mnt/project-files/research-data/'
OUT = D + 'tiingo_delisted/'
END = '2022-12-31'

def fetch(t):
    u = (f'https://api.tiingo.com/tiingo/daily/{t.lower().replace(".", "-")}/prices?startDate=2010-01-01&endDate={END}'
         '&format=csv&columns=date,close,adjClose,adjOpen,adjVolume,divCash,splitFactor')
    r = urllib.request.Request(u, headers={'Authorization': 'Token ' + tf.TOK})
    b = urllib.request.urlopen(r, timeout=60).read()
    tf.record(len(b))
    return b

if __name__ == '__main__':
    lim = int(sys.argv[1]) if len(sys.argv) > 1 else 45
    os.makedirs(OUT, exist_ok=True)
    x = pd.read_csv(D + 'sec_exit_tickers.csv', dtype=str).dropna(subset=['ticker'])
    done = acc = rej = err = 0
    log = open(OUT + 'fetch_log.txt', 'a')
    for _, r in x.iterrows():
        base = OUT + f"{r.cik}_{r.ticker}.csv"
        if any(os.path.exists(base + s) for s in ('', '.reject', '.err')): continue
        if done >= lim: break
        done += 1
        try:
            b = fetch(r.ticker)
        except urllib.error.HTTPError as e:
            open(base + '.err', 'w').write(f'HTTP {e.code}\n'); err += 1; log.write(f'{r.ticker} err {e.code}\n'); continue
        if b[:6] == b'Error:':
            if b'not found' in b:
                open(base + '.err', 'w').write(b.decode(errors='replace') + '\n'); err += 1; log.write(f'{r.ticker} not found\n'); continue
            log.write(f'stop: {b[:80]!r}\n'); print('Tiingo refused:', b[:100].decode(errors='replace')); break
        try:
            df = pd.read_csv(io.BytesIO(b))
            lastp = str(df.date.max())[:7] if len(df) else ''
        except Exception as e:
            open(base + '.err', 'w').write(f'parse {e}\n'); err += 1; continue
        # Accept window (revised 1 Dec before any test used the data): companies keep filing ~12-15 months after the
        # stock stops trading (10-K/final reports), so the last price may sit up to 24 months before the last SEC
        # filing; a series still trading at 2022-12 for a company whose SEC filings stopped before 2022-07 is a
        # reused ticker and is rejected.
        lim_m = (pd.Period(r['last'], 'M') + 3).strftime('%Y-%m') if r['last'] < '2022-07' else '2022-12'
        if lim_m >= '2022-12' and r['last'] < '2022-07': lim_m = '2022-11'
        lo_m = (pd.Period(min(r['last'], '2022-12'), 'M') - 24).strftime('%Y-%m')
        if lastp and lo_m <= lastp <= lim_m:
            open(base, 'wb').write(b); acc += 1; log.write(f'{r.ticker} ok last {lastp} sec {r["last"]}\n')
        else:
            open(base + '.reject', 'wb').write(f'# last price {lastp or "none"} vs SEC last {r["last"]}\n'.encode() + b); rej += 1
            log.write(f'{r.ticker} reject last {lastp} sec {r["last"]}\n')
    print(f'fetched {done}: accepted {acc}, rejected {rej}, errors {err}; '
          f'total accepted {sum(f.endswith(".csv") for f in os.listdir(OUT))} of {len(x)}')
