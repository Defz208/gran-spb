"""GRAN: leads, a private staff inbox, and live customer status cards."""
import json
import math
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

PRIVATE = Path(os.environ.get('GRAN_BOT_PRIVATE', Path(__file__).resolve().parents[1] / 'work' / 'bot-private'))
FIELDS = [('description','Коротко опишите задачу. Если удобно, добавьте район, площадь и желаемые сроки.') ,('phone','Оставьте номер телефона или нажмите «Поделиться телефоном».')]
LABELS = [('name','Имя в Telegram'),('phone','Телефон'),('description','Задача')]

class APIError(RuntimeError):
    def __init__(self, code=0, description='Connection failed'):
        super().__init__(description)
        self.code = code

class Telegram:
    def __init__(self, token): self.token = token
    def call(self, method, **params):
        request = urllib.request.Request('https://api.telegram.org/bot'+self.token+'/'+method, data=json.dumps(params).encode(), headers={'Content-Type':'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=40) as response: data=json.load(response)
        except urllib.error.HTTPError as error:
            try: data=json.loads(error.read())
            except Exception: raise APIError(error.code, 'Telegram request rejected') from None
        except Exception: raise APIError() from None
        if not data.get('ok'): raise APIError(data.get('error_code',0),data.get('description','Telegram request rejected'))
        return data['result']
    def send(self, chat, text, **extra): return self.call('sendMessage',chat_id=chat,text=text,**extra)
    def edit(self, chat, message, text, **extra):
        try: return self.call('editMessageText',chat_id=chat,message_id=message,text=text,**extra)
        except APIError as error:
            if error.code==400 and 'message is not modified' in str(error): return True
            raise

class Bot:
    def __init__(self, api, group, database, admins=()):
        self.api,self.group,self.admins=api,int(group),set(map(int,admins))
        self.db=sqlite3.connect(database)
        self.db.row_factory=sqlite3.Row
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS sessions(id INTEGER PRIMARY KEY,data TEXT);
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value INTEGER);
        CREATE TABLE IF NOT EXISTS requests(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER NOT NULL,data TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'sending',group_message INTEGER,customer_message INTEGER,answer TEXT,dirty INTEGER NOT NULL DEFAULT 1,created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS reply_prompts(admin INTEGER,prompt INTEGER,request INTEGER,PRIMARY KEY(admin,prompt));
        CREATE TABLE IF NOT EXISTS chat_messages(uid INTEGER NOT NULL,message INTEGER NOT NULL,created INTEGER NOT NULL,PRIMARY KEY(uid,message));
        ''')
    def get(self, uid):
        row=self.db.execute('SELECT data FROM sessions WHERE id=?',(uid,)).fetchone()
        return json.loads(row['data']) if row else None
    def save(self, uid, state):
        self.db.execute('INSERT OR REPLACE INTO sessions VALUES (?,?)',(uid,json.dumps(state,ensure_ascii=False)));self.db.commit()
    def remember_message(self,uid,message):
        self.db.execute('INSERT OR IGNORE INTO chat_messages VALUES (?,?,?)',(uid,message,int(time.time())));self.db.commit()
    def send_chat(self,uid,text,**extra):
        message=self.api.send(uid,text,**extra)
        self.remember_message(uid,message['message_id'])
        return message
    def clear_chat(self,uid):
        rows=self.db.execute('SELECT message FROM chat_messages WHERE uid=? ORDER BY message',(uid,)).fetchall()
        for row in rows:
            message=row['message']
            try:self.api.call('deleteMessage',chat_id=uid,message_id=message)
            except APIError as error:
                # Retry temporary failures next time; remove permanently undeletable entries.
                if error.code==0 or error.code==429 or error.code>=500:continue
            self.db.execute('DELETE FROM chat_messages WHERE uid=? AND message=?',(uid,message));self.db.commit()
    def home_keyboard(self,uid):
        row=[{'text':'Оформить заказ'}]
        if uid in self.admins:row.append({'text':'Открыть заявки'})
        return {'keyboard':[row],'resize_keyboard':True,'is_persistent':True}
    def home(self,uid,text='Выберите действие.'):
        return self.send_chat(uid,'ГРАНЬ · Отделка квартир\n'+text,reply_markup=self.home_keyboard(uid))
    def request(self, rid): return self.db.execute('SELECT * FROM requests WHERE id=?',(rid,)).fetchone()
    def change(self,rid,**values):
        self.db.execute('UPDATE requests SET '+','.join(k+'=?' for k in values)+' WHERE id=?',(*values.values(),rid));self.db.commit()
    def summary(self,data): return '\n'.join(label+': '+data[key] for key,label in LABELS)
    def prompt(self,uid,index):
        keyboard={'keyboard':[[{'text':'Поделиться телефоном','request_contact':True}]],'resize_keyboard':True,'one_time_keyboard':True} if index==1 else {'remove_keyboard':True}
        self.send_chat(uid,FIELDS[index][1]+'\n\nОтменить: /cancel',reply_markup=keyboard)
    def customer_text(self,r, delivered=False):
        status='answered' if delivered else r['status']
        sent=status in ('sent','read','answer_pending','answered')
        read=status in ('read','answer_pending','answered')
        lines=[f'Заявка №{r["id"]} · ГРАНЬ','',('✅' if sent else '⏳')+' Отправлено',('✅' if read else '○')+' Прочитано',('✅' if status=='answered' else '○')+' Ответ доставлен','']
        if status=='answered': lines+=['Ответ бригады:',r['answer']]
        elif status in ('sent','read','answer_pending'):
            lines+=['Ваша заявка рассматривается. Когда подготовим ответ, напишем вам здесь или свяжемся по указанному телефону — СМС либо звонком.','Статус в этом сообщении обновится автоматически.']
        elif status=='failed': lines+=['Не удалось доставить заявку бригаде. Повторить отправку: /retry.']
        elif status=='uncertain': lines+=['Telegram не подтвердил доставку. Проверяем результат; повторно отправлять заявку пока не нужно.']
        else: lines+=['Передаём заявку бригаде…']
        return '\n'.join(lines)
    def sync(self,rid):
        r=self.request(rid)
        if not r: return
        # Edits are safe to retry after a timeout; the same message is updated.
        delivered=r['status']=='answer_pending'
        text=self.customer_text(r,delivered)
        try:
            if r['customer_message']:
                self.api.edit(r['uid'],r['customer_message'],text)
            else:
                msg=self.send_chat(r['uid'],text,reply_markup={'remove_keyboard':True})
                self.change(rid,customer_message=msg['message_id'])
            self.change(rid,dirty=0,**({'status':'answered'} if delivered else {}))
        except APIError: pass
    def deliver(self,rid):
        r=self.request(rid)
        if r['status'] not in ('sending','failed'): return
        self.change(rid,status='sending',dirty=1)
        try:
            # The group receives only the application. No controls or subsequent chatter.
            message=self.api.send(self.group,f'Новая заявка №{rid} · ГРАНЬ\n\n'+self.summary(json.loads(r['data'])))
        except APIError as error:
            # A timeout can happen after delivery: never retry that send automatically.
            self.change(rid,status='failed' if error.code in (400,401,403,429) else 'uncertain',dirty=1)
        else: self.change(rid,status='sent',group_message=message['message_id'],dirty=1)
        self.sync(rid)
    def inbox(self,uid):
        rows=self.db.execute('SELECT id,status,data FROM requests ORDER BY id DESC LIMIT 15').fetchall()
        names={'sent':'новая','read':'прочитана','answer_pending':'доставляем ответ','answered':'ответ доставлен','failed':'не доставлена','uncertain':'доставка не подтверждена','sending':'отправляется'}
        buttons=[[{'text':f'№{r["id"]} · {json.loads(r["data"])["name"][:25]} · {names[r["status"]]}','callback_data':f'view:{r["id"]}'}] for r in rows]
        if rows:self.send_chat(uid,'Заявки · ГРАНЬ\nВыберите заявку.',reply_markup={'inline_keyboard':buttons})
        else:self.send_chat(uid,'Заявок пока нет.',reply_markup=self.home_keyboard(uid))
    def staff_card(self,uid,rid):
        r=self.request(rid)
        if not r: return
        keys=[]
        if r['status'] in ('sent','read'): keys=[[{'text':'Отметить прочитанной','callback_data':f'read:{rid}'},{'text':'Ответить','callback_data':f'reply:{rid}'}]]
        if r['status']=='uncertain': keys=[[{'text':'Вижу заявку в группе','callback_data':f'received:{rid}'}]]
        status={'sent':'Отправлена','read':'Прочитана','answer_pending':'Ответ ожидает доставки','answered':'Ответ доставлен','uncertain':'Доставка не подтверждена','failed':'Не доставлена','sending':'Отправляется'}[r['status']]
        text=f'Заявка №{rid}\nСтатус: {status}\n\n'+self.summary(json.loads(r['data']))
        if r['answer']: text+='\n\nОтвет:\n'+r['answer']
        self.send_chat(uid,text,reply_markup={'inline_keyboard':keys})
    def callback(self,q):
        uid=q['from']['id'];msg=q.get('message',{})
        if uid not in self.admins or msg.get('chat',{}).get('type')!='private' or msg['chat']['id']!=uid:
            self.api.call('answerCallbackQuery',callback_query_id=q['id'],text='Доступ только для бригады.');return
        try: action,value=q.get('data','').split(':',1);rid=int(value)
        except ValueError: return
        r=self.request(rid)
        if not r: return
        self.api.call('answerCallbackQuery',callback_query_id=q['id'])
        if action=='view': self.staff_card(uid,rid)
        elif action in ('read','received'):
            expected='uncertain' if action=='received' else 'sent'
            if r['status']==expected:self.change(rid,status='sent' if action=='received' else 'read',dirty=1);self.sync(rid)
            self.staff_card(uid,rid)
        elif action=='reply' and r['status'] in ('sent','read'):
            self.change(rid,status='read',dirty=1);self.sync(rid)
            prompt=self.send_chat(uid,f'Ответ клиенту по заявке №{rid}.\nОтветьте на это сообщение текстом (до 2000 символов). Перед отправкой покажу подтверждение.',reply_markup={'force_reply':True,'selective':True})
            self.db.execute('INSERT OR REPLACE INTO reply_prompts VALUES (?,?,?)',(uid,prompt['message_id'],rid));self.db.commit()
        elif action=='send':
            draft=self.get(uid)
            if not draft or draft.get('reply_request')!=rid: return
            if r['status'] not in ('sent','read'):self.send_chat(uid,'Ответ уже отправлен или ожидает доставки.');return
            self.change(rid,answer=draft['reply_text'],status='answer_pending',dirty=1)
            self.save(uid,{'staff':True});self.sync(rid)
            self.staff_card(uid,rid)
    def handle(self,update):
        if 'callback_query' in update: self.callback(update['callback_query']);return
        m=update.get('message')
        if not m or m.get('chat',{}).get('type')!='private':return
        uid=m['from']['id'];text=m.get('text','').strip();command=text.split(' ')[0].split('@')[0]
        self.remember_message(uid,m['message_id'])
        if command=='/start':
            self.clear_chat(uid);self.save(uid,{'menu':True})
            self.home(uid,'Оформить заказ или открыть заявки.' if uid in self.admins else 'Чтобы оставить заявку, нажмите кнопку ниже.')
            return
        if command=='/admin' or text=='Открыть заявки':
            if uid in self.admins:
                self.clear_chat(uid);self.save(uid,{'menu':True});self.inbox(uid)
            else:self.send_chat(uid,'Заявки доступны только сотрудникам бригады.')
            return
        if text=='Оформить заказ':
            self.clear_chat(uid)
            name=' '.join(part for part in (m['from'].get('first_name'),m['from'].get('last_name')) if part).strip()
            self.save(uid,{'index':0,'data':{'name':name or m['from'].get('username','Клиент')}})
            self.prompt(uid,0);return
        if uid in self.admins and m.get('reply_to_message'):
            row=self.db.execute('SELECT request FROM reply_prompts WHERE admin=? AND prompt=?',(uid,m['reply_to_message']['message_id'])).fetchone()
            if row:
                if not 1<=len(text)<=2000:self.send_chat(uid,'Нужен текст от 1 до 2000 символов.');return
                self.save(uid,{'reply_request':row['request'],'reply_text':text})
                self.send_chat(uid,f'Отправить клиенту по заявке №{row["request"]}?\n\n'+text,reply_markup={'inline_keyboard':[[{'text':'Отправить ответ','callback_data':f'send:{row["request"]}'}]]});return
        if command=='/cancel':
            self.clear_chat(uid)
            self.db.execute('DELETE FROM sessions WHERE id=?',(uid,));self.db.commit()
            self.save(uid,{'menu':True});self.home(uid,'Черновик отменён. Выберите действие.')
            return
        if command=='/status':
            r=self.db.execute('SELECT * FROM requests WHERE uid=? ORDER BY id DESC LIMIT 1',(uid,)).fetchone()
            if r:self.sync(r['id']);self.send_chat(uid,self.customer_text(self.request(r['id'])))
            else:self.send_chat(uid,'У вас пока нет заявок.',reply_markup=self.home_keyboard(uid))
            return
        state=self.get(uid)
        if command=='/retry':
            r=self.db.execute("SELECT * FROM requests WHERE uid=? ORDER BY id DESC LIMIT 1",(uid,)).fetchone()
            if r and r['status']=='failed':self.deliver(r['id'])
            else:self.send_chat(uid,'Повторная отправка сейчас не требуется. Статус: /status')
            return
        if state and 'index' in state:
            index=state.get('index',-1);data=state.get('data',{})
            expected={key for key,_ in FIELDS[:index]} if 0<=index<=len(FIELDS) else None
            if expected is None or not expected.issubset(data):
                name=' '.join(part for part in (m['from'].get('first_name'),m['from'].get('last_name')) if part).strip()
                self.save(uid,{'index':0,'data':{'name':name or m['from'].get('username','Клиент')}})
                self.send_chat(uid,'Форма заявки обновилась. Давайте начнём коротко.')
                self.prompt(uid,0);return
        if not state or 'index' not in state:
            if state and state.get('menu'):self.home(uid,'Выберите действие.');return
            self.send_chat(uid,'Нажмите /start, чтобы открыть меню, или /status, чтобы проверить заявку.',reply_markup=self.home_keyboard(uid));return
        index=state['index']
        if index==len(FIELDS):
            if text!='Отправить заявку':self.send_chat(uid,'Нажмите «Отправить заявку» или /cancel.');return
            with self.db:
                row=self.db.execute('INSERT INTO requests(uid,data,created) VALUES (?,?,?)',(uid,json.dumps(state['data'],ensure_ascii=False),int(time.time())))
                rid=row.lastrowid
                self.db.execute('INSERT OR REPLACE INTO sessions VALUES (?,?)',(uid,json.dumps({'sent':rid})))
            self.deliver(rid);return
        key=FIELDS[index][0]
        if key=='phone' and m.get('contact'):
            if m['contact'].get('user_id')!=uid:self.send_chat(uid,'Поделитесь своим номером или введите его текстом.');return
            text=m['contact']['phone_number']
        valid=2<=len(text)<=(1000 if key=='description' else 100)
        if key=='phone':valid=bool(re.fullmatch(r'\+?[\d\s()\-]{10,25}',text)) and 10<=len(re.sub(r'\D','',text))<=15
        if not valid:self.send_chat(uid,'Проверьте ответ: '+FIELDS[index][1]);return
        state['data'][key]=text;state['index']+=1;self.save(uid,state)
        if state['index']==len(FIELDS):
            self.send_chat(uid,'Проверьте заявку:\n\n'+self.summary(state['data'])+'\n\nПосле подтверждения заявку увидит только бригада в закрытой группе. Изменить: /start. Отменить: /cancel.',reply_markup={'keyboard':[[{'text':'Отправить заявку'}]],'resize_keyboard':True})
        else:self.prompt(uid,state['index'])
    def run(self):
        # An interrupted send may have reached Telegram. Do not create a duplicate.
        self.db.execute("UPDATE requests SET status='uncertain',dirty=1 WHERE status='sending'");self.db.commit()
        row=self.db.execute("SELECT value FROM meta WHERE key='offset'").fetchone();offset=row['value'] if row else 0
        while True:
            try:
                for r in self.db.execute('SELECT id FROM requests WHERE dirty=1 LIMIT 20').fetchall():self.sync(r['id'])
                updates=self.api.call('getUpdates',offset=offset,timeout=15,allowed_updates=['message','callback_query'])
                for update in updates:
                    self.handle(update);offset=update['update_id']+1
                    self.db.execute("INSERT OR REPLACE INTO meta VALUES ('offset',?)",(offset,));self.db.commit()
            except APIError as error:
                print('Telegram temporarily unavailable; code',error.code,flush=True);time.sleep(5)

def main():
    config=json.loads((PRIVATE/'config.json').read_text(encoding='utf-8'))
    if not config.get('group_id') or not config.get('admin_ids'):raise SystemExit('Group and staff account are not configured yet.')
    # Prevent accidental simultaneous polling with the same bot on this computer.
    import msvcrt
    lock=open(PRIVATE/'bot.lock','a+b');lock.seek(0)
    if lock.read(1)==b'':lock.write(b'0');lock.flush()
    lock.seek(0)
    try:msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
    except OSError:raise SystemExit('Bot is already running.')
    api=Telegram(config['token']);identity=api.call('getMe')
    print('Started @'+identity['username'],flush=True)
    Bot(api,config['group_id'],str(PRIVATE/'sessions.sqlite'),config['admin_ids']).run()
if __name__=='__main__':main()
