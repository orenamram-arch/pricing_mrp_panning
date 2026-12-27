import io
import os
import re
from urllib.parse import quote

import pandas as pd
import requests
import streamlit as st

st.set_page_config(page_title='Component Sourcing Finder', layout='wide')
st.title('Component Price & Lead Time Finder')
st.caption('Live supplier offers. Missing prices are not estimated.')

COLUMNS = ['Requested MPN', 'Manufacturer', 'Matched MPN', 'Supplier', 'Quantity requested', 'Currency', 'Unit price', 'Extended price', 'Price breaks', 'Stock', 'Lead time', 'MOQ', 'Lifecycle', 'Datasheet', 'Product URL', 'Status']


def secret(name):
    try:
        return str(st.secrets.get(name, os.getenv(name, '')))
    except Exception:
        return os.getenv(name, '')


def number(value):
    if value is None:
        return None
    s = re.sub(r'[^0-9.,-]', '', str(value).strip())
    if not s or s == '-':
        return None
    if ',' in s and '.' in s:
        if s.rfind(',') > s.rfind('.'):
            s = s.replace('.', '').replace(',', '.')
        else:
            s = s.replace(',', '')
    elif ',' in s:
        right = s.rsplit(',', 1)[1]
        s = s.replace(',', '') if len(right) == 3 else s.replace(',', '.')
    try:
        return float(s)
    except ValueError:
        return None


def empty(mpn, supplier, qty, status='No exact MPN match'):
    row = {key: None for key in COLUMNS}
    row.update({'Requested MPN': mpn, 'Supplier': supplier, 'Quantity requested': qty, 'Status': status})
    return row


def select_price(breaks, qty):
    applicable = [(q, p) for q, p in breaks if q <= qty]
    return max(applicable, key=lambda pair: pair[0])[1] if applicable else None


def safe_http_error(response, supplier):
    """Avoid printing request URLs containing credentials."""
    status = response.status_code
    try:
        payload = response.json()
        detail = payload.get('error_description') or payload.get('error') or payload.get('message') or payload.get('Message')
        if not isinstance(detail, str) or any(word in detail.lower() for word in ('key=', 'secret', 'token=', 'apikey', 'client_id=')):
            detail = None
    except (ValueError, AttributeError):
        detail = None
    hints = {('DigiKey', 401): 'Check Production credentials and 2-legged OAuth entitlement.',
             ('DigiKey', 403): 'Check Product Information V4 Production subscription.',
             ('Mouser', 403): 'Check Search API key approval and restrictions.'}
    return f'{supplier} HTTP {status}' + (f' ({detail[:100]})' if detail else '') + '. ' + hints.get((supplier, status), 'Check supplier permissions or limits.')


def mouser_lookup(mpn, qty, key):
    url = 'https://api.mouser.com/api/v1/search/partnumber'
    payload = {'SearchByPartRequest': {'mouserPartNumber': mpn, 'partSearchOptions': 'None'}}
    response = requests.post(url, params={'apiKey': key}, json=payload, timeout=30)
    if not response.ok:
        raise ValueError(safe_http_error(response, 'Mouser'))
    data = response.json()
    if data.get('Errors'):
        raise ValueError(str(data['Errors'])[:200])
    rows = []
    for part in (data.get('SearchResults') or {}).get('Parts') or []:
        matched = str(part.get('ManufacturerPartNumber') or '').strip()
        if matched.casefold() != mpn.casefold():
            continue
        breaks = []
        currencies = set()
        for entry in part.get('PriceBreaks') or []:
            q, price = number(entry.get('Quantity')), number(entry.get('Price'))
            if q is not None and price is not None and q > 0:
                breaks.append((int(q), price))
            if entry.get('Currency'):
                currencies.add(str(entry['Currency']))
        price = select_price(breaks, qty)
        row = empty(mpn, 'Mouser', qty)
        row.update({'Manufacturer': part.get('Manufacturer'), 'Matched MPN': matched,
                    'Currency': ', '.join(sorted(currencies)) or None,
                    'Unit price': price, 'Extended price': round(price * qty, 4) if price is not None else None,
                    'Price breaks': '; '.join(f'{q}: {p:g}' for q, p in sorted(breaks)) or None,
                    'Stock': part.get('Availability'), 'Lead time': part.get('LeadTime'),
                    'MOQ': part.get('Min'), 'Lifecycle': part.get('LifecycleStatus'),
                    'Datasheet': part.get('DataSheetUrl'), 'Product URL': part.get('ProductDetailUrl'),
                    'Status': 'Matched' if price is not None else 'Matched; no applicable price break'})
        rows.append(row)
    return rows or [empty(mpn, 'Mouser', qty)]


@st.cache_data(ttl=1800, show_spinner=False)
def digikey_token(client_id, client_secret):
    response = requests.post('https://api.digikey.com/v1/oauth2/token', data={
        'client_id': client_id, 'client_secret': client_secret, 'grant_type': 'client_credentials'}, timeout=30)
    if not response.ok:
        raise ValueError(safe_http_error(response, 'DigiKey'))
    return response.json()['access_token']


def digikey_lookup(mpn, qty, client_id, client_secret, account_id):
    headers = {'Authorization': f'Bearer {digikey_token(client_id, client_secret)}',
               'X-DIGIKEY-Client-Id': client_id, 'X-DIGIKEY-Locale-Site': 'IL',
               'X-DIGIKEY-Locale-Language': 'en', 'X-DIGIKEY-Locale-Currency': 'USD'}
    if account_id:
        headers['X-DIGIKEY-Account-Id'] = account_id
    response = requests.get(f'https://api.digikey.com/products/v4/search/{quote(mpn, safe="")}/pricing',
                            headers=headers, params={'limit': 10, 'offset': 0}, timeout=30)
    if not response.ok:
        raise ValueError(safe_http_error(response, 'DigiKey'))
    rows = []
    for product in response.json().get('Products') or []:
        matched = str(product.get('ManufacturerProductNumber') or product.get('ManufacturerPartNumber') or '').strip()
        if matched.casefold() != mpn.casefold():
            continue
        breaks = []
        for item in product.get('StandardPricing') or product.get('ProductVariations') or []:
            if not isinstance(item, dict):
                continue
            for entry in item.get('StandardPricing') or item.get('Pricing') or [item]:
                if not isinstance(entry, dict):
                    continue
                q = number(entry.get('BreakQuantity') or entry.get('Quantity'))
                p = number(entry.get('UnitPrice') or entry.get('Price'))
                if q is not None and p is not None:
                    breaks.append((int(q), p))
        price = select_price(breaks, qty)
        manufacturer = product.get('Manufacturer') or {}
        row = empty(mpn, 'DigiKey', qty)
        row.update({'Manufacturer': manufacturer.get('Name') if isinstance(manufacturer, dict) else manufacturer,
                    'Matched MPN': matched, 'Currency': 'USD', 'Unit price': price,
                    'Extended price': round(price * qty, 4) if price is not None else None,
                    'Price breaks': '; '.join(f'{q}: {p:g}' for q, p in sorted(breaks)) or None,
                    'Stock': product.get('QuantityAvailable'), 'Lead time': product.get('ManufacturerLeadWeeks'),
                    'MOQ': product.get('MinimumOrderQuantity'), 'Lifecycle': product.get('ProductStatus'),
                    'Datasheet': product.get('DatasheetUrl'), 'Product URL': product.get('ProductUrl'),
                    'Status': 'Matched' if price is not None else 'Matched; pricing unavailable'})
        rows.append(row)
    return rows or [empty(mpn, 'DigiKey', qty)]


with st.sidebar:
    st.header('Supplier connections')
    mouser_key = st.text_input('Mouser API key', value=secret('MOUSER_API_KEY'), type='password')
    digi_id = st.text_input('DigiKey Client ID', value=secret('DIGIKEY_CLIENT_ID'))
    digi_secret = st.text_input('DigiKey Client Secret', value=secret('DIGIKEY_CLIENT_SECRET'), type='password')
    digi_account = st.text_input('DigiKey Account ID (optional)', value=secret('DIGIKEY_ACCOUNT_ID'))
    use_mouser = st.checkbox('Search Mouser', value=True)
    use_digi = st.checkbox('Search DigiKey', value=False)
    st.warning('For a public app, protect API quotas with authentication or usage limits. Do not publish keys in GitHub.')

mode = st.radio('Input method', ['Paste MPNs', 'Upload Excel / CSV'], horizontal=True)
items = []
if mode == 'Paste MPNs':
    raw = st.text_area('One MPN per line; optionally add quantity after comma', placeholder='LM358DR,100\nSTM32F103C8T6,1000')
    default_qty = st.number_input('Default quantity', min_value=1, value=100)
    for line in raw.splitlines():
        cells = [x.strip() for x in line.split(',')]
        if cells[0]:
            try:
                qty = int(cells[1]) if len(cells) > 1 and cells[1] else default_qty
            except ValueError:
                qty = 0
            items.append((cells[0], qty))
else:
    upload = st.file_uploader('Upload Excel or CSV', type=['xlsx', 'csv'])
    if upload:
        try:
            df = pd.read_excel(upload, engine='openpyxl', dtype=str) if upload.name.endswith('.xlsx') else pd.read_csv(upload, dtype=str)
            if df.empty or len(df.columns) == 0:
                st.error('The file is empty.')
            else:
                mpn_col = st.selectbox('MPN column', df.columns)
                qty_col = st.selectbox('Quantity column', ['(default)'] + list(df.columns))
                default_qty = st.number_input('Default quantity', min_value=1, value=100)
                for _, record in df.iterrows():
                    mpn = str(record[mpn_col]).strip() if pd.notna(record[mpn_col]) else ''
                    if mpn:
                        try:
                            qty = int(float(record[qty_col])) if qty_col != '(default)' and pd.notna(record[qty_col]) else default_qty
                        except (ValueError, TypeError):
                            qty = 0
                        items.append((mpn, qty))
        except Exception as exc:
            st.error(f'File read error: {exc}')

if st.button('Search live supplier offers', type='primary'):
    if not items:
        st.error('Enter an MPN or upload a file.')
    elif any(q <= 0 for _, q in items):
        st.error('All quantities must be positive integers.')
    elif not ((use_mouser and mouser_key) or (use_digi and digi_id and digi_secret)):
        st.error('Provide credentials for at least one enabled supplier.')
    else:
        rows = []
        unique_items = list(dict.fromkeys(items))
        progress = st.progress(0)
        for index, (mpn, qty) in enumerate(unique_items):
            suppliers = [
                (use_mouser, 'Mouser', mouser_lookup, (mpn, qty, mouser_key)),
                (use_digi, 'DigiKey', digikey_lookup, (mpn, qty, digi_id, digi_secret, digi_account))]
            for enabled, supplier, lookup, args in suppliers:
                if not enabled:
                    continue
                try:
                    rows.extend(lookup(*args))
                except Exception as exc:
                    rows.append(empty(mpn, supplier, qty, f'API error: {str(exc)[:160]}'))
            progress.progress((index + 1) / len(unique_items))
        st.session_state['results'] = pd.DataFrame(rows, columns=COLUMNS)

if 'results' in st.session_state:
    results = st.session_state['results']
    st.subheader('Supplier offers')
    st.dataframe(results, use_container_width=True, hide_index=True)
    priced = results.dropna(subset=['Unit price']).copy()
    if not priced.empty:
        st.subheader('Lowest listed price per currency')
        best = priced.sort_values('Extended price').drop_duplicates(['Requested MPN', 'Quantity requested', 'Currency'])
        st.dataframe(best, use_container_width=True, hide_index=True)
        st.caption('Prices exclude shipping/taxes and may not reflect negotiated terms. Different currencies are not compared.')
    else:
        st.info('No applicable price was returned. Check Price breaks and Status; verify the MPN and quantity.')
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        results.to_excel(writer, index=False, sheet_name='All offers')
        if not priced.empty:
            best.to_excel(writer, index=False, sheet_name='Lowest listed')
    st.download_button('Download Excel', data=output.getvalue(), file_name='component_sourcing_results.xlsx',
                       mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
