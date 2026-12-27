import os
import io
import time
import requests
import pandas as pd
import streamlit as st
from dotenv import load_dotenv

load_dotenv()
st.set_page_config(page_title='Component Sourcing Finder', layout='wide')
st.title('Component Price & Lead Time Finder')
st.caption('Live supplier data only. Missing fields are shown as unavailable, never estimated.')

COLUMNS = ['Requested MPN','Manufacturer','Matched MPN','Supplier','Quantity requested','Currency','Unit price','Extended price','Price breaks','Stock','Lead time','MOQ','Lifecycle','Datasheet','Product URL','Status']

def val(x):
    return x if x not in ('', None) else None

def num(x):
    try:
        return float(str(x).replace(',','').replace('$','').strip())
    except (ValueError, TypeError):
        return None

def price_for_quantity(breaks, qty):
    valid = [(q,p) for q,p in breaks if q is not None and p is not None and q <= qty]
    return max(valid, key=lambda x:x[0])[1] if valid else None

def base_row(mpn, supplier, qty):
    return dict(zip(COLUMNS, [mpn,None,None,supplier,qty,None,None,None,None,None,None,None,None,None,None,'No matching offer']))

def mouser_lookup(mpn, qty, key):
    endpoint = 'https://api.mouser.com/api/v1/search/partnumber'
    response = requests.post(endpoint, params={'apiKey':key}, json={'SearchByPartRequest':{'mouserPartNumber':mpn,'partSearchOptions':'None'}}, timeout=25)
    response.raise_for_status()
    data = response.json()
    if data.get('Errors'):
        raise ValueError(str(data['Errors']))
    parts = data.get('SearchResults',{}).get('Parts',[]) or []
    rows=[]
    for part in parts:
        matched = str(part.get('ManufacturerPartNumber') or '').strip()
        if matched.casefold() != mpn.casefold():
            continue
        breaks=[]
        for entry in part.get('PriceBreaks',[]) or []:
            q=num(entry.get('Quantity'))
            p=num(entry.get('Price'))
            if q is not None and p is not None: breaks.append((int(q),p))
        unit=price_for_quantity(breaks,qty)
        row=base_row(mpn,'Mouser',qty)
        row.update({'Manufacturer':val(part.get('Manufacturer')),'Matched MPN':matched,'Currency':val((part.get('PriceBreaks') or [{}])[0].get('Currency')),'Unit price':unit,'Extended price':round(unit*qty,4) if unit is not None else None,'Price breaks':'; '.join(f'{q}: {p:g}' for q,p in sorted(breaks)),'Stock':val(part.get('Availability')),'Lead time':val(part.get('LeadTime')),'MOQ':val(part.get('Min')),'Lifecycle':val(part.get('LifecycleStatus')),'Datasheet':val(part.get('DataSheetUrl')),'Product URL':val(part.get('ProductDetailUrl')),'Status':'Matched' if unit is not None else 'Matched; no applicable price break'})
        rows.append(row)
    return rows or [base_row(mpn,'Mouser',qty)]

@st.cache_data(ttl=1800, show_spinner=False)
def digikey_token(client_id, client_secret):
    r=requests.post('https://api.digikey.com/v1/oauth2/token',data={'client_id':client_id,'client_secret':client_secret,'grant_type':'client_credentials'},timeout=25)
    r.raise_for_status()
    return r.json()['access_token']

def digikey_lookup(mpn,qty,client_id,client_secret,account_id):
    from urllib.parse import quote
    token=digikey_token(client_id,client_secret)
    headers={'Authorization':f'Bearer {token}','X-DIGIKEY-Client-Id':client_id,'X-DIGIKEY-Locale-Site':'IL','X-DIGIKEY-Locale-Language':'en','X-DIGIKEY-Locale-Currency':'USD'}
    if account_id: headers['X-DIGIKEY-Account-Id']=account_id
    url=f'https://api.digikey.com/products/v4/search/{quote(mpn,safe="")}/pricing'
    r=requests.get(url,headers=headers,params={'limit':10,'offset':0},timeout=25)
    r.raise_for_status()
    data=r.json()
    products=data.get('Products') or data.get('products') or []
    rows=[]
    for p in products:
        matched=str(p.get('ManufacturerProductNumber') or p.get('ManufacturerPartNumber') or '').strip()
        if matched.casefold()!=mpn.casefold(): continue
        pricing=p.get('StandardPricing') or p.get('ProductVariations') or []
        breaks=[]
        if isinstance(pricing,list):
            for item in pricing:
                if not isinstance(item,dict): continue
                for b in (item.get('StandardPricing') or item.get('Pricing') or [item]):
                    if not isinstance(b,dict): continue
                    q=num(b.get('BreakQuantity') or b.get('Quantity'))
                    price=num(b.get('UnitPrice') or b.get('Price'))
                    if q is not None and price is not None: breaks.append((int(q),price))
        unit=price_for_quantity(breaks,qty)
        manufacturer=p.get('Manufacturer') or {}
        row=base_row(mpn,'DigiKey',qty)
        row.update({'Manufacturer':manufacturer.get('Name') if isinstance(manufacturer,dict) else manufacturer,'Matched MPN':matched,'Currency':'USD','Unit price':unit,'Extended price':round(unit*qty,4) if unit is not None else None,'Price breaks':'; '.join(f'{q}: {v:g}' for q,v in sorted(breaks)),'Stock':p.get('QuantityAvailable'),'Lead time':p.get('ManufacturerLeadWeeks'),'MOQ':p.get('MinimumOrderQuantity'),'Lifecycle':p.get('ProductStatus'),'Datasheet':p.get('DatasheetUrl'),'Product URL':p.get('ProductUrl'),'Status':'Matched' if unit is not None else 'Matched; check supplier price structure'})
        rows.append(row)
    return rows or [base_row(mpn,'DigiKey',qty)]

with st.sidebar:
    st.header('Supplier connections')
    mouser_key=st.text_input('Mouser API key',value=os.getenv('MOUSER_API_KEY',''),type='password')
    digi_id=st.text_input('DigiKey Client ID',value=os.getenv('DIGIKEY_CLIENT_ID',''))
    digi_secret=st.text_input('DigiKey Client Secret',value=os.getenv('DIGIKEY_CLIENT_SECRET',''),type='password')
    digi_account=st.text_input('DigiKey Account ID (if required)',value=os.getenv('DIGIKEY_ACCOUNT_ID',''))
    use_mouser=st.checkbox('Search Mouser',value=True)
    use_digi=st.checkbox('Search DigiKey',value=False)
    st.info('Credentials stay in this app session. Use environment variables for deployment. DigiKey availability depends on account/API access.')

mode=st.radio('Input method',['Paste MPNs','Upload Excel / CSV'],horizontal=True)
requests_list=[]
if mode=='Paste MPNs':
    raw=st.text_area('One MPN per line (optional quantity after comma)',placeholder='LM358DR,100\nSTM32F103C8T6,1000',height=130)
    default_qty=st.number_input('Default quantity',min_value=1,max_value=100000000, value=100,step=1)
    for line in raw.splitlines():
        cells=[c.strip() for c in line.split(',')]
        if cells[0]:
            try: qty=int(cells[1]) if len(cells)>1 and cells[1] else default_qty
            except ValueError: qty=0
            requests_list.append((cells[0],qty))
else:
    upload=st.file_uploader('Excel or CSV with MPN and optional Quantity columns',type=['xlsx','csv'])
    if upload:
        try:
            df=pd.read_excel(upload,engine='openpyxl') if upload.name.lower().endswith('.xlsx') else pd.read_csv(upload)
            st.dataframe(df.head(10),hide_index=True)
            mpn_col=st.selectbox('MPN column',df.columns,index=next((i for i,c in enumerate(df.columns) if str(c).lower() in ('mpn','manufacturer part number','part number')),0))
            qty_col=st.selectbox('Quantity column',['(use default)']+list(df.columns))
            default_qty=st.number_input('Default quantity',min_value=1,value=100)
            for _,row in df.iterrows():
                mpn=str(row[mpn_col]).strip() if pd.notna(row[mpn_col]) else ''
                if mpn:
                    try: qty=int(row[qty_col]) if qty_col!='(use default)' and pd.notna(row[qty_col]) else default_qty
                    except (ValueError,TypeError): qty=0
                    requests_list.append((mpn,qty))
        except Exception as e: st.error(f'Unable to read file: {e}')

if st.button('Search live supplier offers',type='primary'):
    if not requests_list: st.error('Enter at least one MPN.')
    elif any(q<=0 for _,q in requests_list): st.error('All quantities must be positive integers.')
    elif not ((use_mouser and mouser_key) or (use_digi and digi_id and digi_secret)):
        st.error('Enable a supplier and provide its API credentials. No sample prices will be substituted.')
    else:
        rows=[]
        progress=st.progress(0)
        unique=list(dict.fromkeys(requests_list))
        for idx,(mpn,qty) in enumerate(unique):
            for enabled,provider,fn,args in [
                (use_mouser,'Mouser',mouser_lookup,(mpn,qty,mouser_key)),
                (use_digi,'DigiKey',digikey_lookup,(mpn,qty,digi_id,digi_secret,digi_account))]:
                if not enabled: continue
                try: rows.extend(fn(*args))
                except Exception as e:
                    row=base_row(mpn,provider,qty)
                    row['Status']=f'API error: {str(e)[:180]}'
                    rows.append(row)
            progress.progress((idx+1)/len(unique))
        result=pd.DataFrame(rows,columns=COLUMNS)
        st.session_state['result']=result

if 'result' in st.session_state:
    result=st.session_state['result']
    st.subheader('Supplier offers')
    st.dataframe(result,use_container_width=True,hide_index=True)
    priced=result.dropna(subset=['Unit price']).copy()
    if not priced.empty:
        best=priced.sort_values('Extended price').drop_duplicates(['Requested MPN','Quantity requested'])
        st.subheader('Lowest listed extended price per MPN and quantity')
        st.caption('Compare only offers in the same currency; supplier pricing may exclude shipping, taxes and contractual discounts.')
        st.dataframe(best,use_container_width=True,hide_index=True)
    output=io.BytesIO()
    with pd.ExcelWriter(output,engine='openpyxl') as writer:
        result.to_excel(writer,index=False,sheet_name='All offers')
        if not priced.empty: best.to_excel(writer,index=False,sheet_name='Lowest listed')
    st.download_button('Download Excel results',data=output.getvalue(),file_name='component_sourcing_results.xlsx',mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
