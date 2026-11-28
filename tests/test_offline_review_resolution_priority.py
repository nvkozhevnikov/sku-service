from copy import deepcopy
from universal_supplier.characteristic_evidence import property_key
from universal_supplier.offline_review_resolution import compare_typed
from tests.test_offline_review_resolution import pair


def test_genitive_bore_and_counterspindle_are_distinct():
    assert property_key('Диаметр отверстия шпинделя, мм','lathe')=='spindle_bore'
    for label in ('Отверстие противошпинделя, (мм)','Отверстие контршпинделя, мм','counter spindle bore','sub spindle bore','Конус шпинделя'):
        assert property_key(label,'lathe')!='spindle_bore'
    assert property_key('Диаметр отверстия шпинделя, мм','grinder') is None














def test_main_counterspindle_not_false_contradiction_but_main_difference_blocks():
    r,t=pair('S300SM/1100')
    p=[{'name':'Расстояние между центрами, мм','value':'1100'},
       {'name':'Отверстие в шпинделе, мм','value':'91'},
       {'name':'Отверстие противошпинделя, мм','value':'66'}]
    r['observed_properties']=deepcopy(p);t['observed_properties']=deepcopy(p)
    typed=compare_typed(r,t)
    assert typed['independent_identity_support'] and not typed['contradictions']
    t['observed_properties'][1]['value']='92'
    assert compare_typed(r,t)['contradictions']


