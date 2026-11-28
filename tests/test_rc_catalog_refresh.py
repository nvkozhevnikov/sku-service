import pytest
from universal_supplier.rc_catalog_refresh import rc_availability
from universal_supplier.rc_catalog_refresh import apply_one

def row(state='price_on_request',price=''):
    return {'price_state':state,'price_amount':price,'alias_evidence':{'hidden_price':'0'},'identity_conflict':False}
def test_availability_schema_bridge_keeps_raw_separate():
    assert rc_availability('on_request')=='preorder'
    assert rc_availability('in_stock')=='in_stock'
    with pytest.raises(ValueError):rc_availability('invented')
def test_rc_replay_exits_before_any_projection_or_observation_write():
    class Cursor:
        def __init__(self):self.sql=[];self.answer=None
        def execute(self,sql,args=()):
            self.sql.append(sql)
            if sql.startswith('SELECT id FROM suppliers'):self.answer=(1,)
            elif sql.startswith('SELECT id,raw_data'):self.answer=(42,{},'old','article','url','url',True,None)
            elif sql.startswith('SELECT id FROM supplier_http_captures'):self.answer=(99,)
        def fetchone(self):return self.answer
    cursor=Cursor();r={**row(),'supplier_code':'optimum','source_identity':'123'}
    result=apply_one(cursor,r,commit='fixture',observed_at='2026-10-02',evidence_ref='fixture://snapshot')
    assert result['exact_noop'] and result['source_product_id']==42
    assert not any(sql.startswith(('INSERT','UPDATE','DELETE')) for sql in cursor.sql)
def test_rc_writer_rejects_unapproved_namespace_and_identity_conflict_before_sql():
    for supplier,conflict in [('production',False),('optimum',True)]:
        with pytest.raises(ValueError):
            apply_one(None,{'supplier_code':supplier,'identity_conflict':conflict},commit='x',observed_at='x',evidence_ref='x')
