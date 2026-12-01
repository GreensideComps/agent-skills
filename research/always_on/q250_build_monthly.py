"""Q250: turn accepted Tiingo delisted series (research-data/tiingo_delisted/<cik>_<ticker>.csv) into month-end rows in
the prices_monthly format (cik,ticker,month,close_raw,adjclose,currency) -> research-data/delisted_prices_monthly.csv.gz.
The last month row is the last trading day (for takeovers that is the deal-close price). Data <= 2022-12-31."""
import glob, os, pandas as pd
D = '/mnt/project-files/research-data/'
rows = []
for f in sorted(glob.glob(D + 'tiingo_delisted/*.csv')):
    cik, tic = os.path.basename(f)[:-4].split('_', 1)
    x = pd.read_csv(f, parse_dates=['date']).sort_values('date')
    x = x[x.date <= '2022-12-31']
    if x.empty: continue
    g = x.groupby(x.date.dt.to_period('M')).last()
    for p, r in g.iterrows():
        rows.append((int(cik), tic, p.to_timestamp('M').strftime('%Y-%m-%d'), r.close, r.adjClose, 'USD'))
out = pd.DataFrame(rows, columns=['cik', 'ticker', 'month', 'close_raw', 'adjclose', 'currency'])
out.to_csv(D + 'delisted_prices_monthly.csv.gz', index=False)
m = pd.read_csv(D + 'monthly_metrics.csv.gz', usecols=['cik', 'month'])
p = pd.read_csv(D + 'prices_monthly.csv.gz', usecols=['cik'])
ciks = set(out.cik)
print(f'{len(out)} rows, {len(ciks)} companies; in monthly_metrics: {len(ciks & set(m.cik))}; '
      f'already in prices_monthly: {len(ciks & set(p.cik))}; last months: {out.groupby("cik").month.max().str[:4].value_counts().sort_index().to_dict()}')
