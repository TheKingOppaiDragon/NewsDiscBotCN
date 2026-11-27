import sys, json
sys.path.insert(0, '.')
import bot
c = bot.BiliClient(bot.BILI_UID)
items = c.fetch_dynamics()
print('items:', len(items), '| err:', c.last_error)
targets = {'1275365902648344601','1275365717946925072'}
for it in items:
    did = str(it.get('id_str') or '')
    if did in targets:
        md = it.get('modules',{}).get('module_dynamic',{}) or {}
        major = md.get('major') or {}
        print('TROVATO', did, '| top type:', it.get('type'), '| major.type:', major.get('type') or '(vuoto)', '| has_major:', bot.has_major_type(it))
        print('  desc:', json.dumps(md.get('desc'), ensure_ascii=False)[:300])
        print('  modules keys:', list((it.get('modules') or {}).keys()))
