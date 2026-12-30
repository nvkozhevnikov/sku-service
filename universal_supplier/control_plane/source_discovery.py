"""Source-specific discovery decoding; network belongs exclusively to host_fetch.

Sitemap candidates are provisional. Only the existing detail parser establishes
identity. KAMI retains ordinary listing/category traversal and pagination.
"""
from urllib.parse import urlsplit, urljoin
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
from .source_jobs import validate_url
from universal_supplier.full_supplier_collection import ROOT_SITEMAPS, _safe_source_url
from universal_supplier.ltt_uss_capture import SOURCE_HOSTS, safe_source_url, is_product_candidate
from universal_supplier.adapters import cnc1_metalcraft, delta_tehno, stanko_tech, yumz
from universal_supplier.adapters.kami import HOST as kami_host, BASE as kami_base
from universal_supplier.adapters.ivstankomaster import (
    CODE as IVSTANKOMASTER, HOST as IV_HOST, BASE as IV_BASE, CATEGORY as IV_CATEGORY,
    checked_url as checked_iv_url, decode_catalog as decode_iv_catalog,
)

HOSTS={**{k:urlsplit(v).hostname for k,v in ROOT_SITEMAPS.items()},
       **{k:next(iter(v)) for k,v in SOURCE_HOSTS.items()}, 'kami':kami_host,
       'partner_st':'partner-st.ru','optimum':'optimum.su', IVSTANKOMASTER:IV_HOST,
       cnc1_metalcraft.CODE:cnc1_metalcraft.HOST, stanko_tech.CODE:stanko_tech.HOST, yumz.CODE:yumz.HOST,
       delta_tehno.CODE:delta_tehno.HOST}

def root_urls(code):
    if code==delta_tehno.CODE:return [delta_tehno.BASE+delta_tehno.ROOT]
    if code==yumz.CODE:return [yumz.BASE+yumz.ROOT]
    if code==stanko_tech.CODE:return [stanko_tech.BASE+stanko_tech.ROOT]
    if code==cnc1_metalcraft.CODE:return [cnc1_metalcraft.BASE+cnc1_metalcraft.ROOT]
    if code==IVSTANKOMASTER:return [IV_BASE+'/category']
    if code=='kami':return [kami_base+'/catalog/',kami_base+'/bu/']
    return [ROOT_SITEMAPS.get(code,'https://'+HOSTS[code]+'/sitemap.xml')]

def validate_node(code,url):
    if code==delta_tehno.CODE:return delta_tehno.checked_url(url)
    if code==yumz.CODE:return yumz.checked_url(url)
    if code==stanko_tech.CODE:return stanko_tech.checked_url(url)
    if code==cnc1_metalcraft.CODE:return cnc1_metalcraft.checked_url(url)
    if code==IVSTANKOMASTER:return checked_iv_url(url, IV_CATEGORY)
    p=urlsplit(url)
    if p.port not in (None,443) or p.fragment:raise ValueError('UNSAFE_DISCOVERY_URL')
    if code in ('partner_st','optimum'):
        from universal_supplier.url_safety import validate_public_http_url
        validate_public_http_url(url,(HOSTS[code],'www.'+HOSTS[code]))
        if p.scheme!='https' or p.query or not p.path.endswith('.xml'):raise ValueError('UNSAFE_NATIVE_SITEMAP')
    elif code=='kami':
        from universal_supplier.adapters.kami import traversal_url_is_safe
        if not traversal_url_is_safe(url):raise ValueError('UNSAFE_KAMI_TRAVERSAL')
    elif code in ROOT_SITEMAPS:_safe_source_url(code,url,sitemap=True)
    else:safe_source_url(code,url,sitemap=True)
    return url

def decode_node(code,url,body):
    """Return (child discovery nodes, provisional product entries)."""
    if code==delta_tehno.CODE:return delta_tehno.decode_catalog(url,body)
    if code==yumz.CODE:return yumz.decode_catalog(url,body)
    if code==stanko_tech.CODE:return stanko_tech.decode_catalog(url,body)
    if code==cnc1_metalcraft.CODE:
        children,products,_=cnc1_metalcraft.decode_catalog(url,body)
        return children,products
    if code==IVSTANKOMASTER:return decode_iv_catalog(url,body)
    if code=='kami':
        from universal_supplier.adapters.kami import parse_listing
        text=body.decode('utf-8');soup=BeautifulSoup(text,'html.parser')
        products=[{'url':v['url'],'discovery_evidence':'productCard'} for v in parse_listing(text,url)]
        children=[]
        for a in soup.select('a[href]'):
            target=urljoin(url,a['href']);p=urlsplit(target)
            category=p.path.startswith(('/catalog/','/bu/')) and len(p.path.strip('/').split('/'))<=2
            page=a.has_attr('data-pagination-button') and bool(p.query)
            if not (category or page):continue
            try:validate_node(code,target)
            except ValueError:
                if page:raise ValueError('UNSAFE_REQUIRED_PAGINATION')
                continue
            children.append(target)
        return sorted(set(children)),list({x['url']:x for x in products}.values())
    if b'<!DOCTYPE' in body.upper() or b'<!ENTITY' in body.upper():raise ValueError('XML_ENTITY_FORBIDDEN')
    root=ET.fromstring(body);kind=root.tag.rsplit('}',1)[-1]
    locs=[x.text.strip() for x in root.iter() if x.tag.rsplit('}',1)[-1]=='loc' and x.text]
    if kind=='sitemapindex':
        children=[]
        for target in locs:
            if target.endswith('sitemap-files.xml'):continue
            if code=='partner_st' and not urlsplit(target).path.rsplit('/',1)[-1].lower().startswith('products'):continue
            validate_node(code,target);children.append(target)
        return sorted(set(children)),[]
    if kind!='urlset':raise ValueError('UNEXPECTED_SITEMAP_ROOT')
    products=[]
    for target in locs:
        try:
            validate_url(code,target)
            if code in SOURCE_HOSTS and not is_product_candidate(code,target)[0]:continue
        except ValueError:continue
        products.append({'url':target,'discovery_evidence':'sitemap_candidate_not_identity'})
    return [],list({x['url']:x for x in products}.values())
