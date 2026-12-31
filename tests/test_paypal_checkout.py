import os,tempfile,unittest
from unittest.mock import patch
from fastapi import FastAPI,HTTPException
from fastapi.testclient import TestClient
import paypal_checkout as p
from customer_accounts import verified_customer
OWNER={'id':'11111111-1111-4111-8111-111111111111','email':'support@scrapradarfamily.com'}
class CheckoutTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.env=patch.dict(os.environ,{'SCRAPRADAR_DB_PATH':self.tmp.name+'/db','PAYPAL_ENVIRONMENT':'sandbox'});self.env.start()
  self.app=FastAPI();self.app.include_router(p.router);self.app.dependency_overrides[verified_customer]=lambda:OWNER
  self.client=TestClient(self.app);self.calls=[];self.subs={};self.plans={};self.mock=patch('paypal_checkout.api',side_effect=self.api);self.mock.start()
 def tearDown(self):self.mock.stop();self.env.stop();self.tmp.cleanup()
 def api(self,path,body=None,request_id=None):
  self.calls.append((path,body,request_id))
  if path=='/v1/catalogs/products':return {'id':'PROD-ABCDE123'}
  if path=='/v1/billing/plans':
   id='P-ABCDE'+str(len(self.plans)+1);self.plans[id]=dict(body,id=id);return self.plans[id]
  if path.startswith('/v1/billing/plans/'):return self.plans[path.split('/')[-1]]
  if path=='/v1/billing/subscriptions':
   id='I-ABCDE'+str(len(self.subs)+1);self.subs[id]=dict(body,id=id,status='ACTIVE',billing_info={'last_payment':{'amount':{'value':'44.95','currency_code':'USD'}}})
   return dict(self.subs[id],links=[{'rel':'approve','href':'https://www.sandbox.paypal.com/webapps/billing/subscriptions?ba_token=test'}])
  return self.subs[path.split('/')[-1]]
 def buy(self,plan='family'):return self.client.post('/api/paypal/pilot/checkout',json={'plan':plan})
 def test_prices_and_duplicate_retries(self):
  for name,expected in [('scrap_radar','19.95'),('board_sense','29.95'),('family','44.95')]:
   a=self.buy(name);b=self.buy(name);self.assertEqual(a.status_code,200,a.text);self.assertEqual(a.json(),b.json())
   plan=list(self.plans.values())[-1];self.assertEqual(plan['billing_cycles'][0]['pricing_scheme']['fixed_price']['value'],expected);self.assertEqual(len(plan['billing_cycles']),1)
  self.assertEqual(len(self.subs),3)
 def test_battery_sandbox_price_and_retry(self):
  first=self.buy('battery_sense');second=self.buy('battery_sense')
  self.assertEqual(first.status_code,200,first.text)
  self.assertEqual(first.json(),second.json())
  self.assertFalse(first.json()['paid_access_enabled'])
  plan=list(self.plans.values())[-1]
  self.assertEqual(plan['billing_cycles'][0]['pricing_scheme']['fixed_price'],{'value':'14.95','currency_code':'USD'})
  self.assertNotIn('battery_sense',__import__('membership_catalog').PLANS)
 def test_posted_identity_price_and_unknown_plan_rejected(self):
  self.assertEqual(self.buy('cheap').status_code,422)
  self.assertEqual(self.client.post('/api/paypal/pilot/checkout',json={'plan':'family','amount':1,'customer_id':'other'}).status_code,422);self.assertEqual(self.calls,[])
 def test_owner_live_and_unsigned_gates(self):
  self.app.dependency_overrides[verified_customer]=lambda:dict(OWNER,email='other@example.com');self.assertEqual(self.buy().status_code,403)
  self.app.dependency_overrides[verified_customer]=lambda:OWNER
  with patch.dict(os.environ,{'PAYPAL_ENVIRONMENT':'live'}):self.assertEqual(self.buy().status_code,503)
  self.app.dependency_overrides.clear();self.assertEqual(self.buy().status_code,401);self.assertEqual(self.calls,[])
 def test_provider_reconciliation_isolated_no_paid_grant(self):
  intent=self.buy().json()['intent'];d=self.client.get('/api/paypal/pilot/intents/'+intent+'?status=ACTIVE&paid=true').json()
  self.assertTrue(d['test_payment_recorded']);self.assertFalse(d['paid_access_enabled'])
  self.app.dependency_overrides[verified_customer]=lambda:dict(OWNER,id='22222222-2222-4222-8222-222222222222')
  self.assertEqual(self.client.get('/api/paypal/pilot/intents/'+intent).status_code,404)
 def test_tampered_binding_and_price_fail_closed(self):
  intent=self.buy().json()['intent'];sub=list(self.subs.values())[0];sub['custom_id']='wrong'
  self.assertEqual(self.client.get('/api/paypal/pilot/intents/'+intent).status_code,409);sub['custom_id']=intent
  list(self.plans.values())[0]['billing_cycles'][0]['pricing_scheme']['fixed_price']['value']='0.01'
  self.assertEqual(self.client.get('/api/paypal/pilot/intents/'+intent).status_code,409)
 def test_redirect_allowlist(self):
  for href in ['https://www.paypal.com/webapps/billing/subscriptions?x=1','https://www.sandbox.paypal.com.evil.test/webapps/billing/subscriptions?x=1']:
   with self.assertRaises(HTTPException):p.approval_url({'links':[{'rel':'approve','href':href}]})

 def test_cancelled_retest_preserves_history_and_reuses_new_pending_attempt(self):
  first=self.buy().json()['intent'];old=list(self.subs.values())[0]
  old['status']='CANCELLED'
  second=self.buy();self.assertEqual(second.status_code,200,second.text)
  new=second.json()['intent'];self.assertNotEqual(first,new)
  self.assertEqual(self.buy().json()['intent'],new);self.assertEqual(len(self.subs),2)
  self.assertEqual(self.client.get('/api/paypal/pilot/intents/'+first).json()['state'],'CANCELLED')
  with p.connect() as c:
   self.assertEqual(c.execute('SELECT COUNT(*) FROM paypal_pilot_intents').fetchone()[0],2)
 def test_stored_terminal_state_cannot_replace_canonical_active_subscription(self):
  first=self.buy().json()['intent']
  with p.connect() as c:c.execute("UPDATE paypal_pilot_intents SET state='CANCELLED'");c.commit()
  self.assertEqual(self.buy().json()['intent'],first);self.assertEqual(len(self.subs),1)
 def test_retest_provider_failure_keeps_original_attempt(self):
  first=self.buy().json()['intent'];list(self.subs.values())[0]['status']='CANCELLED'
  real=self.api
  def fail(path,body=None,request_id=None):
   if path.startswith('/v1/billing/subscriptions/'):raise HTTPException(502,'Retry')
   return real(path,body,request_id)
  with patch('paypal_checkout.api',side_effect=fail):self.assertEqual(self.buy().status_code,502)
  with p.connect() as c:self.assertEqual(c.execute('SELECT COUNT(*) FROM paypal_pilot_intents').fetchone()[0],1)
  self.assertEqual(len(self.subs),1)

 def test_uncertain_retest_create_retries_same_durable_request_id(self):
  self.buy();list(self.subs.values())[0]['status']='CANCELLED';real=self.api;request_ids=[]
  def fail(path,body=None,request_id=None):
   if path=='/v1/billing/subscriptions':request_ids.append(request_id);raise HTTPException(502,'Retry')
   return real(path,body,request_id)
  with patch('paypal_checkout.api',side_effect=fail):
   self.assertEqual(self.buy().status_code,502);self.assertEqual(self.buy().status_code,502)
  self.assertEqual(request_ids[0],request_ids[1])
  result=self.buy();self.assertEqual(result.status_code,200,result.text)
  self.assertEqual(result.json()['intent'],request_ids[0]);self.assertEqual(len(self.subs),2)

