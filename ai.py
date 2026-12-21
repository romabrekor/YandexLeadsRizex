import os, requests
def generate(lead):
    key=os.getenv("OPENROUTER_API_KEY","").strip()
    if not key: raise RuntimeError("Не задан OPENROUTER_API_KEY")
    prompt=f"""Напиши первое короткое деловое сообщение на русском от веб-разработчика компании.
Компания: {lead.get('name')}
Ниша поиска: {lead.get('niche')}
Описание из карточки: {lead.get('description') or 'нет данных'}
Адрес: {lead.get('address') or 'не указан'}
Предложение: обсудить создание или улучшение сайта.
Правила: 350–550 знаков; персонализируй только на основе указанных фактов; ничего не выдумывай;
не утверждай, что у компании точно нет сайта; без давления, ложной срочности и гарантий;
в конце задай один простой вопрос. Верни только текст сообщения."""
    r=requests.post("https://openrouter.ai/api/v1/chat/completions",
      headers={"Authorization":f"Bearer {key}","Content-Type":"application/json",
      "HTTP-Referer":"https://bot.host.ru","X-Title":"Lead Finder"},
      json={"model":os.getenv("OPENROUTER_MODEL","openai/gpt-4o-mini"),
      "messages":[{"role":"system","content":"Пиши честные, ненавязчивые деловые сообщения."},
      {"role":"user","content":prompt}],"temperature":0.65,"max_tokens":300},timeout=60)
    if r.status_code!=200: raise RuntimeError(f"OpenRouter HTTP {r.status_code}: {r.text[:600]}")
    try: return r.json()["choices"][0]["message"]["content"].strip()
    except Exception: raise RuntimeError(f"Некорректный ответ OpenRouter: {r.text[:500]}")
