import argparse,csv,os,re,sys,time
from urllib.parse import quote,urljoin
import requests
from playwright.sync_api import sync_playwright

PHONE=re.compile(r"(?:\+7|8)[\s(.-]*\d{3}[\s).-]*\d{3}[\s.-]*\d{2}[\s.-]*\d{2}")
SOCIAL=("vk.com","instagram.com","wa.me","t.me","telegram.me","youtube.com","ok.ru","facebook.com")
def phone_norm(s):
 d=re.sub(r"\D","",s or "")
 if len(d)==11 and d[0]=="8": d="7"+d[1:]
 elif len(d)==10: d="7"+d
 return "+"+d if len(d)==11 and d[0]=="7" else ""
def real_site(u): return bool(u) and not any(x in u.lower() for x in SOCIAL)
def get_cards(page,limit):
 out={}
 links=page.locator('a[href*="/org/"]')
 for i in range(min(links.count(),limit*6)):
  try:
   a=links.nth(i); href=a.get_attribute("href") or ""; name=(a.inner_text(timeout=1000) or "").strip().split("\n")[0]
   if not href or not name: continue
   if href.startswith("/"): href=urljoin("https://yandex.ru",href)
   snippet=a.evaluate("""e=>{let n=e;for(let i=0;i<7&&n;i++,n=n.parentElement){let t=(n.innerText||'').trim();if(t.length>30&&t.length<3000)return t}return e.innerText||''}""")
   out[href.split("?")[0]]={"name":name[:180],"card_url":href,"description":snippet[:1200]}
  except Exception: pass
  if len(out)>=limit: break
 return list(out.values())
def detail(browser,item,city,niche):
 p=browser.new_page(); x={"name":item["name"],"phone":"","address":"","rating":"","reviews":"","website":"",
 "card_url":item["card_url"],"city":city,"niche":niche,"description":item["description"]}
 try:
  p.goto(item["card_url"],wait_until="domcontentloaded",timeout=30000); p.wait_for_timeout(1600)
  body=p.locator("body").inner_text(timeout=6000); m=PHONE.search(body)
  if m: x["phone"]=phone_norm(m.group())
  lines=[z.strip() for z in body.splitlines() if z.strip()]
  for z in lines:
   if not x["address"] and any(k in z.lower() for k in ("улица","проспект","переулок","шоссе","площадь")) and len(z)<200: x["address"]=z
   if not x["rating"] and re.fullmatch(r"[0-5],[0-9]",z): x["rating"]=z
   if not x["reviews"] and re.search(r"\d+\\s+(отзыв|оцен)",z.lower()): x["reviews"]=z
  a=p.locator('a[href^="http"]')
  for j in range(min(a.count(),100)):
   try:
    u=a.nth(j).get_attribute("href") or ""
    if u and "yandex." not in u and real_site(u): x["website"]=u; break
   except Exception: pass
 except Exception as e: print(f"Карточка {item['name']}: {e}",file=sys.stderr)
 finally: p.close()
 return x
def main():
 ap=argparse.ArgumentParser()
 ap.add_argument("--city",default=os.getenv("CITY","Москва")); ap.add_argument("--query",default=os.getenv("QUERY","стоматология"))
 ap.add_argument("--limit",type=int,default=int(os.getenv("LIMIT","30"))); a=ap.parse_args()
 limit=max(1,min(a.limit,100)); rows=[]; captcha=False
 with sync_playwright() as pw:
  b=pw.chromium.launch(headless=True,args=["--no-sandbox"])
  ctx=b.new_context(user_agent="Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 Chrome/120.0.0.0 Mobile Safari/537.36",
   viewport={"width":390,"height":844},locale="ru-RU")
  p=ctx.new_page()
  try:
   p.goto("https://yandex.ru/maps/?text="+quote(a.query+" "+a.city),wait_until="domcontentloaded",timeout=45000)
   p.wait_for_timeout(4500)
   for _ in range(8):
    body=(p.locator("body").inner_text(timeout=5000) or "").lower()
    if "подтвердите, что запросы отправляли вы" in body or ("робот" in body and "провер" in body): captcha=True; break
    if len(get_cards(p,limit))>=limit: break
    p.mouse.wheel(0,1300); p.wait_for_timeout(2200)
   cards=get_cards(p,limit); print("Карточек найдено:",len(cards))
   for n,item in enumerate(cards,1):
    print(f"Проверка {n}/{len(cards)}: {item['name']}")
    x=detail(ctx,item,a.city,a.query)
    if x["phone"] and not real_site(x["website"]): rows.append(x)
    time.sleep(.5)
  finally: ctx.close(); b.close()
 unique={r["phone"]:r for r in rows}; rows=list(unique.values())
 with open("leads.csv","w",newline="",encoding="utf-8-sig") as f:
  w=csv.writer(f); w.writerow(["Название","Телефон","Адрес","Рейтинг","Отзывы","Ссылка на карточку","Город","Ниша","Сайт","Описание"])
  for x in rows: w.writerow([x[k] for k in ("name","phone","address","rating","reviews","card_url","city","niche","website","description")])
 print("Найдено компаний с телефоном и без обычного сайта:",len(rows))
 if captcha: print("ВНИМАНИЕ: Яндекс, возможно, показал CAPTCHA.")
 endpoint=os.getenv("BOT_INGEST_URL","").rstrip("/"); secret=os.getenv("INGEST_SECRET","")
 if endpoint and secret and rows:
  r=requests.post(endpoint+"/ingest",headers={"X-Ingest-Secret":secret},json={"leads":rows},timeout=90)
  r.raise_for_status(); print("Ответ бота:",r.json())
 elif not endpoint or not secret: print("Нет BOT_INGEST_URL/INGEST_SECRET: CSV сохранён, но в бота не отправлен.")
if __name__=="__main__": main()
