from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from flask_migrate import Migrate
from flask_cors import CORS
from datetime import datetime, date, timedelta
import os
import re
import secrets
import base64
from io import BytesIO
import qrcode
from werkzeug.security import generate_password_hash, check_password_hash
from config import Config
from models import db, Client, VisitHistory, Employee, Achievement, ClientAchievement, Promotion, Referral, check_achievements, init_achievements
from models import Product, ScratchReward, ConsumptionCategory, Evaluation, Order
import requests as http_requests

app = Flask(__name__)
app.config.from_object(Config)
db.init_app(app)
migrate = Migrate(app, db)

from pos_api import pos_api
app.register_blueprint(pos_api)

try:
    from sqlalchemy import text as _sqltext2
    with app.app_context():
        db.session.execute(_sqltext2("ALTER TABLE clients ADD COLUMN IF NOT EXISTS source VARCHAR(20)"))
        db.session.execute(_sqltext2("ALTER TABLE clients ADD COLUMN IF NOT EXISTS source_detail VARCHAR(30)"))
        db.session.commit()
except Exception as _e2:
    print("migracion source:", _e2)

SOURCE_LABELS = {'anfitrion': 'Anfitrión del club', 'redes': 'Redes sociales', 'amigo': 'Amigo o conocido'}

def source_label(client):
    base = SOURCE_LABELS.get(getattr(client, 'source', None))
    if not base:
        return 'Sin dato'
    if client.source == 'redes' and getattr(client, 'source_detail', None):
        return base + ' (' + client.source_detail + ')'
    return base

# Agrega la columna created_at a clients si no existe (seguro de repetir)
try:
    from sqlalchemy import text as _sqltext
    with app.app_context():
        db.session.execute(_sqltext("ALTER TABLE clients ADD COLUMN IF NOT EXISTS created_at TIMESTAMP"))
        db.session.commit()
except Exception as _e:
    print("migracion created_at:", _e)

def notify_admin_new_client(client):
    """Aviso por Telegram al administrador. Si no hay variables, no hace nada."""
    token = os.environ.get('TELEGRAM_BOT_TOKEN')
    chat_id = os.environ.get('TELEGRAM_CHAT_ID')
    if not token or not chat_id:
        return
    try:
        hora = (datetime.utcnow() - timedelta(hours=6)).strftime('%d/%m/%Y %H:%M')
        texto = "🆕 Nuevo registro en Club Etla\n👤 %s\n📱 %s\n🕒 %s" % (client.name, client.whatsapp, hora) + "\n📍 " + source_label(client)
        http_requests.post("https://api.telegram.org/bot%s/sendMessage" % token,
                           json={'chat_id': chat_id, 'text': texto}, timeout=5)
    except Exception as e:
        print("telegram:", e)
CORS(app)

SUPABASE_URL = os.environ.get('SUPABASE_URL', 'https://ijxynllcahohcgfoqpzt.supabase.co')
SUPABASE_SERVICE_KEY = os.environ.get('SUPABASE_SERVICE_KEY')

def upload_product_image(file_storage):
    if not file_storage:
        print("⚠️ DEBUG upload: no llegó ningún archivo")
        return None
    if not SUPABASE_SERVICE_KEY:
        print("⚠️ DEBUG upload: SUPABASE_SERVICE_KEY no está configurada")
        return None
    ext = file_storage.filename.rsplit('.', 1)[-1].lower() if '.' in file_storage.filename else 'jpg'
    filename = f"{secrets.token_hex(8)}.{ext}"
    file_bytes = file_storage.read()
    print(f"🔍 DEBUG upload: subiendo {filename}, {len(file_bytes)} bytes")
    upload_url = f"{SUPABASE_URL}/storage/v1/object/product-images/{filename}"
    resp = http_requests.post(
        upload_url,
        headers={
            'Authorization': f'Bearer {SUPABASE_SERVICE_KEY}',
            'Content-Type': file_storage.mimetype or 'image/jpeg'
        },
        data=file_bytes
    )
    print(f"🔍 DEBUG upload: respuesta {resp.status_code} - {resp.text[:300]}")
    if resp.status_code in (200, 201):
        return f"{SUPABASE_URL}/storage/v1/object/public/product-images/{filename}"
    return None

def clean_phone(phone):
    digits = re.sub(r'\D', '', phone)
    if len(digits) == 10:
        digits = '52' + digits
    return '+' + digits

def generate_qr_secret():
    return secrets.token_hex(16)

def generate_referral_code(name):
    import hashlib
    return hashlib.md5(f"{name}{secrets.token_hex(4)}".encode()).hexdigest()[:8].upper()

def generate_qr(client):
    try:
        qr = qrcode.QRCode(version=1, box_size=10, border=4)
        qr.add_data(client.qr_secret)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buffered = BytesIO()
        img.save(buffered, format="PNG")
        img_str = base64.b64encode(buffered.getvalue()).decode()
        client.qr_code = f"data:image/png;base64,{img_str}"
        db.session.commit()
        return img_str
    except Exception as e:
        print(f"Error generando QR: {e}")
        return None

def init_employee():
    if not Employee.query.filter_by(email='admin@clubetla.com').first():
        admin = Employee(
            name='Administrador',
            email='admin@clubetla.com',
            password='admin123',
            role='admin'
        )
        db.session.add(admin)
        db.session.commit()

def get_client_from_session():
    if 'client_id' not in session:
        return None
    return Client.query.get(session['client_id'])

# ========== RUTAS PRINCIPALES ==========

@app.route('/')
def index():
    return render_template('login.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        whatsapp = request.form.get('whatsapp')
        if not whatsapp:
            return jsonify({'error': 'Número requerido'}), 400

        whatsapp = clean_phone(whatsapp)
        client = Client.query.filter_by(whatsapp=whatsapp).first()

        if client:
            session['client_id'] = client.id
            session.permanent = True
            return jsonify({'success': True, 'redirect': url_for('card')})
        else:
            return jsonify({
                'error': 'Número no registrado',
                'redirect_to_register': url_for('register', phone=whatsapp)
            }), 404

    return render_template('login.html')

@app.route('/register', methods=['GET', 'POST'])
def register():
    ref_code = request.args.get('ref')
    phone = request.args.get('phone', '')
    prefill_name = (request.args.get('name', '') or '')[:80]

    if request.method == 'POST':
        name = request.form.get('name')
        whatsapp = request.form.get('whatsapp')
        birthday = request.form.get('birthday')
        referral = request.form.get('referral')
        source = request.form.get('source')
        source_detail = (request.form.get('source_detail') or '').strip()[:30]
        if source not in ('anfitrion', 'redes', 'amigo'):
            source = None
        if source != 'redes':
            source_detail = None

        if not name or not whatsapp:
            return jsonify({'error': 'Nombre y WhatsApp son requeridos'}), 400

        whatsapp = clean_phone(whatsapp)

        existing = Client.query.filter_by(whatsapp=whatsapp).first()
        if existing:
            session['client_id'] = existing.id
            session.permanent = True
            return jsonify({
                'success': True,
                'message': 'Ya estabas registrado',
                'redirect': url_for('card')
            })

        try:
            client = Client(
                name=name,
                whatsapp=whatsapp,
                birthday=datetime.strptime(birthday, '%Y-%m-%d').date() if birthday else None,
                qr_secret=generate_qr_secret(),
                referral_code=generate_referral_code(name),
                source=source,
                source_detail=source_detail
            )

            if referral:
                referrer = Client.query.filter_by(referral_code=referral).first()
                if referrer and referrer.id != client.id:
                    client.referred_by = referrer.id
                    referrer.referrals_count += 1
                    db.session.add(referrer)

            db.session.add(client)
            db.session.commit()
            generate_qr(client)
            notify_admin_new_client(client)
            check_achievements(client)

            session['client_id'] = client.id
            session.permanent = True

            return jsonify({
                'success': True,
                'message': '🎉 Registro exitoso',
                'redirect': url_for('card')
            })

        except Exception as e:
            db.session.rollback()
            print(f"❌ Error: {e}")
            return jsonify({'error': str(e)}), 500

    return render_template('register.html', ref_code=ref_code, phone=phone, prefill_name=prefill_name)

@app.route('/card')
def card():
    client = get_client_from_session()
    if not client:
        return redirect(url_for('login'))
    client.check_monthly_reset()
    
    is_birthday = False
    if client.birthday:
        today = date.today()
        if client.birthday.month == today.month and client.birthday.day == today.day:
            is_birthday = True
    
    referral_data = {
        'current': client.referrals_valid,
        'needed': 3,
        'remaining': 3 - client.referrals_valid if client.referrals_valid < 3 else 0,
        'complete': client.referrals_valid >= 3,
        'message': f"🎯 Llevas {client.referrals_valid} de 3 referidos válidos" if client.referrals_valid < 3 else "🎉 ¡Ya ganaste tu recompensa!"
    }
    
    products = Product.query.filter_by(is_active=True).order_by(Product.id.desc()).all()

    return render_template('client/card.html',
                         client=client,
                         is_birthday=is_birthday,
                         level_data=client.get_level_data(),
                         referral=referral_data,
                         products=products)

@app.route('/scratch')
def scratch():
    client = get_client_from_session()
    if not client:
        return redirect(url_for('login'))
    has_welcome = client.has_welcome_scratch() and client.visits > 0
    has_birthday = client.has_birthday_scratch()
    has_normal = client.scratch_available and not client.scratch_used
    if not has_welcome and not has_birthday and not has_normal:
        return redirect(url_for('card'))
    if has_welcome and not client.scratch_reward:
        client.scratch_reward = 'CUPCAKE'
        db.session.commit()
    elif has_birthday and not has_welcome and not client.scratch_reward:
        client.scratch_reward = client.select_scratch_reward()
        db.session.commit()
    return render_template('client/scratch.html',
                         client=client,
                         is_welcome=has_welcome,
                         is_birthday=has_birthday and not has_welcome,
                         has_normal=has_normal,
                         level_data=client.get_level_data())

@app.route('/health/pin', methods=['GET', 'POST'])
def health_pin():
    client = get_client_from_session()
    if not client:
        return redirect(url_for('login'))
    creating = client.pin_hash is None
    if request.method == 'POST':
        pin = (request.form.get('pin') or '').strip()
        if not pin.isdigit() or len(pin) != 4:
            return jsonify({'error': 'El PIN debe ser de 4 dígitos numéricos'}), 400
        if creating:
            pin2 = (request.form.get('pin2') or '').strip()
            if pin != pin2:
                return jsonify({'error': 'Los PIN no coinciden'}), 400
            client.pin_hash = generate_password_hash(pin)
            db.session.commit()
            session['health_ok'] = client.id
            return jsonify({'success': True, 'redirect': url_for('health')})
        else:
            if check_password_hash(client.pin_hash, pin):
                session['health_ok'] = client.id
                return jsonify({'success': True, 'redirect': url_for('health')})
            return jsonify({'error': 'PIN incorrecto'}), 401
    return render_template('client/health_pin.html', client=client, creating=creating)

@app.route('/pedido', methods=['GET', 'POST'])
def pedido():
    client = get_client_from_session()
    if not client:
        return redirect(url_for('login'))
    if client.client_type not in ('DISTRIBUIDOR', 'CLIENTE_DISTRIBUIDOR'):
        return redirect(url_for('card'))

    if request.method == 'POST':
        order_number = (request.form.get('order_number') or '').strip()
        points_volume = request.form.get('points_volume')
        total_amount = request.form.get('total_amount')
        pickup_reference = (request.form.get('pickup_reference') or '').strip()
        receipt_photo = request.form.get('receipt_photo')
        if not order_number or not points_volume or not total_amount:
            return jsonify({'error': 'Faltan datos del pedido'}), 400
        try:
            points_volume = float(points_volume)
            total_amount = float(total_amount)
        except ValueError:
            return jsonify({'error': 'Puntos o total invalidos'}), 400
        order = Order(
            client_id=client.id,
            order_number=order_number,
            points_volume=points_volume,
            total_amount=total_amount,
            pickup_reference=pickup_reference,
            receipt_photo=receipt_photo,
            order_date=date.today(),
            status='pendiente'
        )
        db.session.add(order)
        db.session.commit()
        return jsonify({'success': True, 'message': '✅ Pedido registrado'})

    orders = Order.query.filter_by(client_id=client.id).order_by(Order.order_date.desc()).all()
    return render_template('client/pedido.html', client=client, orders=orders)

@app.route('/api/admin/clients/<int:client_id>/set-type', methods=['PUT'])
def api_set_client_type(client_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    data = request.json
    client_type = data.get('client_type')
    if client_type not in ('CLIENTE', 'DISTRIBUIDOR', 'CLIENTE_DISTRIBUIDOR'):
        return jsonify({'error': 'Tipo invalido'}), 400
    client.client_type = client_type
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/clients/<int:client_id>/note', methods=['PUT'])
def api_set_client_note(client_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    data = request.json
    client.admin_note = (data.get('note') or '').strip() or None
    db.session.commit()
    return jsonify({'success': True})

@app.route('/health')
def health():
    client = get_client_from_session()
    if not client:
        return redirect(url_for('login'))
    if session.get('health_ok') != client.id:
        return redirect(url_for('health_pin'))

    evals = Evaluation.query.filter_by(client_id=client.id).order_by(Evaluation.eval_date).all()
    latest = evals[-1] if evals else None
    age = None
    diagnostic_blocked = False
    next_eval_days_left = None
    if client.client_type in ('DISTRIBUIDOR', 'CLIENTE_DISTRIBUIDOR') and latest:
        from datetime import timedelta
        if client.health_views_allowed is None:
            client.health_views_allowed = 2
        if client.health_views_used is None:
            client.health_views_used = 0
        if client.health_views_used < client.health_views_allowed:
            client.health_views_used += 1
            db.session.commit()
        else:
            diagnostic_blocked = True
        next_eval_date = latest.eval_date + timedelta(days=5)
        days_left = (next_eval_date - date.today()).days
        if days_left > 0:
            next_eval_days_left = days_left
    if client.birthday:
        today = date.today()
        age = today.year - client.birthday.year - ((today.month, today.day) < (client.birthday.month, client.birthday.day))

    def assess(code, value):
        if value is None:
            return 'info'
        g = client.gender
        if code == 'imc':
            if value < 18.5: return 'low'
            if value < 25: return 'normal'
            if value < 30: return 'high'
            return 'very_high'
        if code == 'body_fat_pct':
            if g == 'F':
                if value < 20: return 'low'
                if value < 30: return 'normal'
                if value < 35: return 'high'
                return 'very_high'
            else:
                if value < 10: return 'low'
                if value < 20: return 'normal'
                if value < 25: return 'high'
                return 'very_high'
        if code == 'muscle_pct':
            if g == 'F':
                return 'normal' if 24 <= value <= 30 else 'attention'
            else:
                return 'normal' if 33 <= value <= 39 else 'attention'
        if code == 'visceral_fat':
            if value < 10: return 'normal'
            if value < 15: return 'high'
            return 'very_high'
        if code == 'body_age':
            if age is None: return 'info'
            if value <= age: return 'normal'
            if value <= age + 10: return 'high'
            return 'very_high'
        return 'info'

    metrics_meta = [
        {'code': 'weight', 'label': 'Peso', 'icon': '⚖️', 'unit': 'kg',
         'explain': 'Tu peso corporal total. Por sí solo no dice mucho — cobra sentido junto con los demás datos.'},
        {'code': 'imc', 'label': 'IMC', 'icon': '📏', 'unit': '',
         'explain': 'Relación entre tu peso y tu estatura. Es una guía general, no distingue entre grasa y músculo.'},
        {'code': 'body_fat_pct', 'label': '% Grasa corporal', 'icon': '🔥', 'unit': '%',
         'explain': 'Es el porcentaje de tu peso que es grasa. Mientras más cerca esté del rango ideal, mejor equilibrio hay entre grasa y músculo.'},
        {'code': 'muscle_pct', 'label': '% Músculo esquelético', 'icon': '💪', 'unit': '%',
         'explain': 'Qué porcentaje de tu cuerpo es músculo. Más músculo suele ayudar a tu metabolismo.'},
        {'code': 'basal_metabolism', 'label': 'Metabolismo basal', 'icon': '🔋', 'unit': 'kcal',
         'explain': 'Son las calorías que tu cuerpo quema en reposo, solo por mantenerte vivo. Entre más músculo tengas, más alto suele ser.'},
        {'code': 'body_age', 'label': 'Edad corporal', 'icon': '🎂', 'unit': 'años',
         'explain': 'Es la edad que tendrías, en promedio, si tu condición física fuera la de otra persona típica. Si es menor que tu edad real, tu cuerpo está mejor de lo esperado; si es mayor, hay oportunidad de mejorar.'},
        {'code': 'visceral_fat', 'label': 'Grasa visceral', 'icon': '🎯', 'unit': '',
         'explain': 'Es la grasa que rodea tus órganos internos, no la que se ve por fuera. Niveles altos aumentan el riesgo cardiovascular aunque el peso se vea normal.'},
    ]
    ideal_map = {
        'imc': '18.5 - 24.9',
        'body_fat_pct': ('20% - 30%' if client.gender == 'F' else '10% - 20%'),
        'muscle_pct': ('24% - 30%' if client.gender == 'F' else '33% - 39%'),
        'visceral_fat': '1 - 9',
        'body_age': (f'{age} años o menos' if age else None),
    }

    metrics = []
    for m in metrics_meta:
        current_value = getattr(latest, m['code']) if latest else None
        goal_field = 'goal_' + m['code'].replace('_pct', '').replace('body_fat', 'body_fat').replace('visceral_fat', 'visceral')
        goal_map = {'weight': client.goal_weight, 'imc': client.goal_imc, 'body_fat_pct': client.goal_body_fat,
                    'muscle_pct': client.goal_muscle, 'visceral_fat': client.goal_visceral}
        history = [{'date': e.eval_date.strftime('%d/%m'), 'value': getattr(e, m['code'])} for e in evals if getattr(e, m['code']) is not None]
        metrics.append({
            **m,
            'value': current_value,
            'status': assess(m['code'], current_value),
            'goal': goal_map.get(m['code']),
            'ideal': ideal_map.get(m['code']),
            'history': history
        })

    classified = {'low','normal','high','very_high','attention'}
    diagnosis_parts = []
    any_classified = False
    for m in metrics:
        if m['status'] in classified:
            any_classified = True
            if m['status'] in ('high', 'very_high', 'attention'):
                nivel = 'muy elevado' if m['status'] == 'very_high' else ('elevado' if m['status'] == 'high' else 'fuera de rango')
                diagnosis_parts.append(f"{m['label']}: {nivel}")
    if diagnosis_parts:
        diagnosis_summary = 'Según tu última evaluación, esto requiere atención: ' + '; '.join(diagnosis_parts) + '.'
    elif any_classified:
        diagnosis_summary = 'Según tu última evaluación, tus valores están dentro de rango normal. ¡Vas muy bien!'
    else:
        diagnosis_summary = None
    return render_template('client/health.html', client=client, age=age, has_data=bool(evals), metrics=metrics, diagnosis_summary=diagnosis_summary, diagnostic_blocked=diagnostic_blocked, next_eval_days_left=next_eval_days_left)

# ========== API CLIENTE ==========

@app.route('/api/client/<int:client_id>')
def get_client_data(client_id):
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    return jsonify({
        'id': client.id,
        'name': client.name,
        'whatsapp': client.whatsapp,
        'visits': client.visits,
        'points': client.points,
        'current_streak': client.current_streak,
        'best_streak': client.best_streak,
        'level': client.get_level(),
        'breakfast_count': client.breakfast_count,
        'free_breakfast': client.free_breakfast_available,
        'qr_code': client.qr_code,
        'has_welcome_scratch': client.has_welcome_scratch(),
        'scratch_available': client.scratch_available,
        'is_vip': client.is_vip,
        'registration_date': client.registration_date.strftime('%d/%m/%Y'),
        'last_visit': client.last_visit_date.strftime('%d/%m/%Y') if client.last_visit_date else 'Nunca'
    })

@app.route('/api/claim-free-breakfast', methods=['POST'])
def claim_free_breakfast():
    client = get_client_from_session()
    if not client:
        return jsonify({'error': 'No autorizado'}), 401
    if client.claim_free_breakfast():
        return jsonify({'success': True, 'message': '🎉 ¡Desayuno Gratis Canjeado!'})
    return jsonify({'error': 'No hay desayuno gratis disponible'}), 400

# ===== RASCADITA =====

@app.route('/api/scratch/welcome/status')
def welcome_scratch_status():
    client = get_client_from_session()
    if not client:
        return jsonify({'error': 'No autorizado'}), 401
    return jsonify({
        'has_welcome_scratch': client.has_welcome_scratch(),
        'message': '🎁 ¡Tienes una Rascadita de Bienvenida!' if client.has_welcome_scratch() else None
    })

@app.route('/api/scratch/welcome/claim', methods=['POST'])
def welcome_scratch_claim():
    client = get_client_from_session()
    if not client:
        return jsonify({'error': 'No autorizado'}), 401
    reward = client.claim_welcome_scratch()
    if reward:
        rewards = client.get_scratch_rewards()
        return jsonify({
            'success': True,
            'reward': reward,
            'reward_name': rewards[reward]['name'],
            'reward_icon': rewards[reward]['icon'],
            'message': f'🎉 ¡Bienvenido! Ganaste {rewards[reward]["icon"]} {rewards[reward]["name"]}'
        })
    return jsonify({'error': 'No hay rascadita de bienvenida'}), 400

@app.route('/api/scratch/status')
def scratch_status():
    client = get_client_from_session()
    if not client:
        return jsonify({'error': 'No autorizado'}), 401
    return jsonify({
        'available': client.scratch_available and not client.scratch_used,
        'scratch_available': client.scratch_available,
        'scratch_used': client.scratch_used
    })

@app.route('/api/scratch/claim', methods=['POST'])
def scratch_claim():
    client = get_client_from_session()
    if not client:
        return jsonify({'error': 'No autorizado'}), 401
    reward = client.claim_scratch()
    if reward:
        rewards = client.get_scratch_rewards()
        return jsonify({
            'success': True,
            'reward': reward,
            'reward_name': rewards[reward]['name'],
            'reward_icon': rewards[reward]['icon'],
            'message': f'🎉 ¡Ganaste {rewards[reward]["icon"]} {rewards[reward]["name"]}!'
        })
    else:
        return jsonify({'error': 'No hay rascadita disponible'}), 400

@app.route('/api/scratch/skip', methods=['POST'])
def scratch_skip():
    client = get_client_from_session()
    if not client:
        return jsonify({'error': 'No autorizado'}), 401
    if not client.scratch_available or client.scratch_used:
        return jsonify({'error': 'No hay rascadita disponible'}), 400
    client.skip_scratch()
    return jsonify({'success': True, 'message': '✅ Seguirás acumulando visitas'})

@app.route('/api/scratch/birthday/claim', methods=['POST'])
def birthday_scratch_claim():
    client = get_client_from_session()
    if not client:
        return jsonify({'error': 'No autorizado'}), 401
    reward = client.claim_birthday_scratch()
    if reward:
        rewards = client.get_scratch_rewards()
        return jsonify({
            'success': True,
            'reward': reward,
            'reward_name': rewards[reward]['name'],
            'reward_icon': rewards[reward]['icon'],
            'message': f'🎂 ¡Feliz cumpleaños! Ganaste {rewards[reward]["icon"]} {rewards[reward]["name"]}'
        })
    return jsonify({'error': 'No hay rascadita de cumpleaños disponible'}), 400

# ===== API EMPLEADO =====

@app.route('/api/scan-qr', methods=['POST'])
def scan_qr():
    data = request.json
    qr_data = data.get('qr_data')
    product_type = data.get('product_type', 'BREAKFAST')
    employee_id = session.get('employee_id')
    
    client = Client.query.filter_by(qr_secret=qr_data).first()
    if not client:
        return jsonify({'error': 'QR no válido'}), 404
    
    today = date.today()
    if client.last_visit_date == today:
        return jsonify({
            'error': 'Ya registraste tu visita hoy',
            'client': client.name
        }), 400
    
    try:
        result = client.add_visit(product_type, employee_id)
        check_achievements(client)
        return jsonify({
            'success': True,
            'message': f'✅ Visita registrada para {client.name}',
            'client': client.name,
            'visits': client.visits,
            'points': client.points,
            'streak': client.current_streak,
            'free_breakfast': client.free_breakfast_available,
            'scratch_available': client.scratch_available,
            'has_welcome_scratch': client.has_welcome_scratch(),
            'breakfast_count': client.breakfast_count,
            'points_earned': result['points'],
            'is_vip': client.is_vip,
            'level': client.get_level()
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

# ===== ADMIN =====

@app.route('/admin')
def admin_dashboard():
    if 'employee_id' not in session:
        return render_template('admin/login.html')
    employee = Employee.query.get(session['employee_id'])
    if not employee or employee.role != 'admin':
        return render_template('admin/login.html')
    stats = {
        'total_clients': Client.query.count(),
        'active_clients': Client.query.filter_by(status='active').count(),
        'total_visits': VisitHistory.query.count(),
        'today_visits': VisitHistory.query.filter_by(visit_date=date.today()).count(),
        'employees': Employee.query.count()
    }
    return render_template('admin/dashboard.html', stats=stats)

@app.route('/admin/clients')
def admin_clients_page():
    if 'employee_id' not in session:
        return render_template('admin/login.html')
    return render_template('admin/clients.html')

@app.route('/api/admin/clients')
def admin_get_clients():
    search = request.args.get('search', '')
    if search:
        clients = Client.query.filter(
            (Client.name.ilike(f'%{search}%')) |
            (Client.whatsapp.like(f'%{search}%'))
        ).all()
    else:
        clients = Client.query.all()
    return jsonify([{
        'id': c.id,
        'name': c.name,
        'whatsapp': c.whatsapp,
        'visits': c.visits,
        'points': c.points,
        'level': c.get_level(),
        'status': c.status,
        'registration_date': c.registration_date.strftime('%d/%m/%Y') if c.registration_date else None,
        'referral_code': c.referral_code
    } for c in clients])

@app.route('/api/admin/clients/<int:client_id>', methods=['DELETE'])
def admin_delete_client(client_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    try:
        VisitHistory.query.filter_by(client_id=client_id).delete()
        Evaluation.query.filter_by(client_id=client_id).delete()
        Order.query.filter_by(client_id=client_id).delete()
        ClientAchievement.query.filter_by(client_id=client_id).delete()
        Referral.query.filter(db.or_(Referral.referrer_id == client_id, Referral.referred_id == client_id)).delete()
        db.session.delete(client)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'No se pudo eliminar: {str(e)}'}), 500

# ===== PRODUCTOS (CATÁLOGO) =====

@app.route('/admin/products')
def admin_products():
    if 'employee_id' not in session:
        return redirect(url_for('login'))
    employee = Employee.query.get(session['employee_id'])
    if not employee or employee.role != 'admin':
        return redirect(url_for('login'))
    return render_template('admin/products.html')

@app.route('/api/admin/products', methods=['GET'])
def api_get_products():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    products = Product.query.order_by(Product.id.desc()).all()
    return jsonify([{
        'id': p.id,
        'name': p.name,
        'description': p.description,
        'price': float(p.price) if p.price is not None else None,
        'image_url': p.image_url,
        'is_active': p.is_active
    } for p in products])

@app.route('/api/admin/products', methods=['POST'])
def api_create_product():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401

    name = request.form.get('name')
    description = request.form.get('description', '')
    price = request.form.get('price')
    image_file = request.files.get('image')

    if not name:
        return jsonify({'error': 'El nombre es requerido'}), 400

    image_url = upload_product_image(image_file) if image_file else None

    product = Product(
        name=name,
        description=description,
        price=float(price) if price else None,
        image_url=image_url,
        is_active=True
    )
    db.session.add(product)
    db.session.commit()
    return jsonify({'success': True, 'id': product.id})

@app.route('/api/admin/products/<int:product_id>/toggle', methods=['POST'])
def api_toggle_product(product_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    product = Product.query.get(product_id)
    if not product:
        return jsonify({'error': 'Producto no encontrado'}), 404
    product.is_active = not product.is_active
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/products/<int:product_id>', methods=['DELETE'])
def api_delete_product(product_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    product = Product.query.get(product_id)
    if not product:
        return jsonify({'error': 'Producto no encontrado'}), 404
    db.session.delete(product)
    db.session.commit()
    return jsonify({'success': True})

# ===== PROMOCIONES =====

@app.route('/admin/rewards')
def admin_rewards():
    if 'employee_id' not in session:
        return redirect(url_for('login'))
    employee = Employee.query.get(session['employee_id'])
    if not employee or employee.role != 'admin':
        return redirect(url_for('login'))
    return render_template('admin/rewards.html')

@app.route('/api/admin/rewards', methods=['GET'])
def api_get_rewards():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    rewards = ScratchReward.query.order_by(ScratchReward.id).all()
    return jsonify([{'id': r.id, 'code': r.code, 'name': r.name, 'icon': r.icon, 'weight': r.weight, 'active': r.active} for r in rewards])

@app.route('/api/admin/rewards', methods=['POST'])
def api_create_reward():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    data = request.json
    code = (data.get('code') or '').strip().upper()
    name = (data.get('name') or '').strip()
    icon = (data.get('icon') or '').strip()
    weight = data.get('weight')
    if not code or not name or not icon or weight is None:
        return jsonify({'error': 'Todos los campos son requeridos'}), 400
    if ScratchReward.query.filter_by(code=code).first():
        return jsonify({'error': 'Ya existe un premio con ese código'}), 400
    reward = ScratchReward(code=code, name=name, icon=icon, weight=float(weight), active=True)
    db.session.add(reward)
    db.session.commit()
    return jsonify({'success': True, 'id': reward.id})

@app.route('/api/admin/rewards/<int:reward_id>', methods=['PUT'])
def api_update_reward(reward_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    reward = ScratchReward.query.get(reward_id)
    if not reward:
        return jsonify({'error': 'Premio no encontrado'}), 404
    data = request.json
    if 'name' in data:
        reward.name = data['name'].strip()
    if 'icon' in data:
        reward.icon = data['icon'].strip()
    if 'weight' in data:
        reward.weight = float(data['weight'])
    if 'active' in data:
        reward.active = bool(data['active'])
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/rewards/<int:reward_id>', methods=['DELETE'])
def api_delete_reward(reward_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    reward = ScratchReward.query.get(reward_id)
    if not reward:
        return jsonify({'error': 'Premio no encontrado'}), 404
    db.session.delete(reward)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/admin/promotions')
def admin_promotions():
    return render_template('admin/promotions.html')

@app.route('/api/promotions', methods=['GET'])
def get_promotions():
    promotions = Promotion.query.filter_by(is_active=True).all()
    return jsonify([{
        'id': p.id,
        'name': p.name,
        'description': p.description,
        'type': p.type,
        'value': p.value,
        'start_date': p.start_date.strftime('%d/%m/%Y'),
        'end_date': p.end_date.strftime('%d/%m/%Y'),
        'is_active': p.is_active,
        'used_count': p.used_count
    } for p in promotions])

@app.route('/api/promotions', methods=['POST'])
def create_promotion():
    data = request.json
    try:
        promo = Promotion(
            name=data['name'],
            description=data.get('description', ''),
            type=data['type'],
            value=data['value'],
            start_date=datetime.strptime(data['start_date'], '%Y-%m-%d').date(),
            end_date=datetime.strptime(data['end_date'], '%Y-%m-%d').date()
        )
        db.session.add(promo)
        db.session.commit()
        return jsonify({'success': True, 'id': promo.id})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

@app.route('/api/promotions/<int:promo_id>/toggle', methods=['POST'])
def toggle_promotion(promo_id):
    promo = Promotion.query.get(promo_id)
    if not promo:
        return jsonify({'error': 'Promoción no encontrada'}), 404
    promo.is_active = not promo.is_active
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/promotions/<int:promo_id>', methods=['DELETE'])
def delete_promotion(promo_id):
    promo = Promotion.query.get(promo_id)
    if not promo:
        return jsonify({'error': 'Promoción no encontrada'}), 404
    db.session.delete(promo)
    db.session.commit()
    return jsonify({'success': True})

# ===== REFERIDOS =====

@app.route('/api/referral/info')
def referral_info():
    client = get_client_from_session()
    if not client:
        return jsonify({'error': 'No autorizado'}), 401
    return jsonify({
        'code': client.referral_code,
        'link': f"/register?ref={client.referral_code}",
        'count': client.referrals_count,
        'valid': client.referrals_valid,
        'progress': {
            'current': client.referrals_valid,
            'needed': 3,
            'remaining': 3 - client.referrals_valid if client.referrals_valid < 3 else 0,
            'complete': client.referrals_valid >= 3,
            'message': f"🎯 Llevas {client.referrals_valid} de 3 referidos válidos" if client.referrals_valid < 3 else "🎉 ¡Ya ganaste tu recompensa!"
        },
        'points_earned': client.referral_points_earned
    })

# ===== QR =====

@app.route('/qr-registro')
def qr_registro():
    import qrcode
    from io import BytesIO
    import base64
    registro_url = url_for('register', _external=True)
    qr = qrcode.QRCode(version=5, box_size=10, border=2)
    qr.add_data(registro_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffered = BytesIO()
    img.save(buffered, format="PNG")
    img_str = base64.b64encode(buffered.getvalue()).decode()
    qr_data = f"data:image/png;base64,{img_str}"
    return render_template('qr_registro.html', qr_registro=qr_data)

# ============================================================
# INICIALIZACIÓN
# ============================================================
with app.app_context():
    db.create_all()
    init_achievements()
    init_employee()
    print("✅ Base de datos lista")

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)

# ===== ESCÁNER DE EMPLEADO =====
@app.route('/employee/scan')
def employee_scan():
    if 'employee_id' not in session:
        return redirect(url_for('login'))
    return render_template('employee/scan.html')

def get_client_scan_alerts(client):
    alerts = []
    today = date.today()
    if client.birthday and client.birthday.month == today.month and client.birthday.day == today.day:
        alerts.append({'icon': '🎂', 'text': 'Hoy es su cumpleaños'})
    pending_orders = Order.query.filter_by(client_id=client.id, status='pendiente').count()
    if pending_orders > 0:
        alerts.append({'icon': '📦', 'text': f'Tiene {pending_orders} pedido(s) pendiente(s) de validar'})
    if client.client_type in ('DISTRIBUIDOR', 'CLIENTE_DISTRIBUIDOR'):
        last_eval = Evaluation.query.filter_by(client_id=client.id).order_by(Evaluation.eval_date.desc()).first()
        if not last_eval:
            alerts.append({'icon': '🩺', 'text': 'Puede realizarse su primera evaluación'})
        else:
            days_since = (today - last_eval.eval_date).days
            if days_since >= 5:
                ok, _ = client_meets_order_requirement(client)
                if ok:
                    alerts.append({'icon': '🩺', 'text': 'Ya puede realizarse su siguiente evaluación'})
    if client.last_visit_date:
        days_inactive = (today - client.last_visit_date).days
        if days_inactive >= 7:
            alerts.append({'icon': '⏰', 'text': f'No visitaba desde hace {days_inactive} días'})
    progress = client.get_cycle_progress()
    remaining = 10 - progress
    if remaining <= 2:
        if remaining <= 0:
            alerts.append({'icon': '🎁', 'text': '¡Esta visita completa su ciclo de Rasca y Gana!'})
        else:
            plural = 's' if remaining != 1 else ''
            alerts.append({'icon': '🎁', 'text': f'Le falta{plural} {remaining} visita{plural} para su próximo Rasca y Gana'})
    if client.admin_note:
        alerts.append({'icon': '📝', 'text': client.admin_note})
    return alerts


@app.route('/api/employee/scan', methods=['POST'])
def api_employee_scan():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    
    data = request.json
    qr_secret = data.get('qr_secret')
    product_type = data.get('product_type', 'BREAKFAST')
    
    client = Client.query.filter_by(qr_secret=qr_secret).first()
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    
    # Registrar visita
    result = client.add_visit(product_type, session['employee_id'])
    
    alerts = get_client_scan_alerts(client)
    return jsonify({
        'success': True,
        'client_name': client.name,
        'visits': client.visits,
        'points': client.points,
        'level': client.get_level(),
        'message': f'✅ Visita registrada para {client.name}',
        'alerts': alerts
    })

@app.route('/api/employee/check-reward', methods=['POST'])
def api_employee_check_reward():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    data = request.json
    qr_secret = data.get('qr_secret')
    client = Client.query.filter_by(qr_secret=qr_secret).first()
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    pending = client.scratch_used and client.scratch_reward and not client.scratch_redeemed
    reward_name = None
    if pending:
        rewards = client.get_scratch_rewards()
        reward_name = rewards.get(client.scratch_reward, {}).get('name', client.scratch_reward)
    return jsonify({
        'client_name': client.name,
        'pending_reward': pending,
        'reward_code': client.scratch_reward if pending else None,
        'reward_name': reward_name
    })

@app.route('/api/employee/redeem-scratch', methods=['POST'])
def api_employee_redeem_scratch():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    data = request.json
    qr_secret = data.get('qr_secret')
    client = Client.query.filter_by(qr_secret=qr_secret).first()
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    reward = client.redeem_scratch()
    if reward:
        rewards = client.get_scratch_rewards()
        reward_name = rewards.get(reward, {}).get('name', reward)
        return jsonify({'success': True, 'reward_name': reward_name, 'message': f'✅  Premio canjeado: {reward_name}'})
    return jsonify({'error': 'No hay premio pendiente de canje'}), 400

@app.route('/admin/consumption')
def admin_consumption():
    if 'employee_id' not in session:
        return redirect(url_for('login'))
    employee = Employee.query.get(session['employee_id'])
    if not employee or employee.role != 'admin':
        return redirect(url_for('login'))
    return render_template('admin/consumption.html')

@app.route('/api/admin/consumption-categories', methods=['GET'])
def api_get_consumption_categories():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    cats = ConsumptionCategory.query.order_by(ConsumptionCategory.id).all()
    return jsonify([{'id': c.id, 'code': c.code, 'name': c.name, 'icon': c.icon, 'active': c.active} for c in cats])

@app.route('/api/admin/consumption-categories', methods=['POST'])
def api_create_consumption_category():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    data = request.json
    code = (data.get('code') or '').strip().upper()
    name = (data.get('name') or '').strip()
    icon = (data.get('icon') or '').strip()
    if not code or not name or not icon:
        return jsonify({'error': 'Todos los campos son requeridos'}), 400
    if ConsumptionCategory.query.filter_by(code=code).first():
        return jsonify({'error': 'Ya existe una categoria con ese codigo'}), 400
    cat = ConsumptionCategory(code=code, name=name, icon=icon, active=True)
    db.session.add(cat)
    db.session.commit()
    return jsonify({'success': True, 'id': cat.id})

@app.route('/api/admin/consumption-categories/<int:cat_id>', methods=['PUT'])
def api_update_consumption_category(cat_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    cat = ConsumptionCategory.query.get(cat_id)
    if not cat:
        return jsonify({'error': 'Categoria no encontrada'}), 404
    data = request.json
    if 'name' in data:
        cat.name = data['name'].strip()
    if 'icon' in data:
        cat.icon = data['icon'].strip()
    if 'active' in data:
        cat.active = bool(data['active'])
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/consumption-categories/<int:cat_id>', methods=['DELETE'])
def api_delete_consumption_category(cat_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    cat = ConsumptionCategory.query.get(cat_id)
    if not cat:
        return jsonify({'error': 'Categoria no encontrada'}), 404
    db.session.delete(cat)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/consumption-stats', methods=['GET'])
def api_consumption_stats():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    totals = {}
    for client in Client.query.all():
        col = client.get_collection()
        for code, qty in col.items():
            totals[code] = totals.get(code, 0) + qty
    cats = {c.code: {'name': c.name, 'icon': c.icon} for c in ConsumptionCategory.query.all()}
    result = []
    for code, total in totals.items():
        info = cats.get(code, {'name': code, 'icon': '❓'})
        result.append({'code': code, 'name': info['name'], 'icon': info['icon'], 'total': total})
    result.sort(key=lambda x: x['total'], reverse=True)
    return jsonify(result)

@app.route('/api/employee/consumption-categories', methods=['GET'])
def api_employee_consumption_categories():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    cats = ConsumptionCategory.query.filter_by(active=True).order_by(ConsumptionCategory.id).all()
    return jsonify([{'code': c.code, 'name': c.name, 'icon': c.icon} for c in cats])

@app.route('/admin/evaluations')
def admin_evaluations():
    if 'employee_id' not in session:
        return redirect(url_for('login'))
    employee = Employee.query.get(session['employee_id'])
    if not employee or employee.role != 'admin':
        return redirect(url_for('login'))
    return render_template('admin/evaluations.html')

@app.route('/api/admin/evaluations/search-clients')
def api_evaluations_search_clients():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify([])
    clients = Client.query.filter(
        db.or_(Client.name.ilike(f'%{q}%'), Client.whatsapp.ilike(f'%{q}%'))
    ).limit(15).all()
    return jsonify([{'id': c.id, 'name': c.name, 'whatsapp': c.whatsapp, 'gender': c.gender} for c in clients])

@app.route('/api/admin/clients/<int:client_id>/profile', methods=['GET'])
def api_client_eval_profile(client_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    age = None
    if client.birthday:
        today = date.today()
        age = today.year - client.birthday.year - ((today.month, today.day) < (client.birthday.month, client.birthday.day))
    evals = Evaluation.query.filter_by(client_id=client_id).order_by(Evaluation.eval_date).all()
    return jsonify({
        'id': client.id,
        'name': client.name,
        'gender': client.gender,
        'height': client.height,
        'birthday': client.birthday.strftime('%Y-%m-%d') if client.birthday else None,
        'age': age,
        'client_type': client.client_type,
        'admin_note': client.admin_note,
        'goals': {
            'goal_weight': client.goal_weight,
            'goal_imc': client.goal_imc,
            'goal_body_fat': client.goal_body_fat,
            'goal_muscle': client.goal_muscle,
            'goal_visceral': client.goal_visceral
        },
        'evaluations': [{
            'id': e.id,
            'eval_date': e.eval_date.strftime('%Y-%m-%d'),
            'weight': e.weight,
            'imc': e.imc,
            'body_fat_pct': e.body_fat_pct,
            'muscle_pct': e.muscle_pct,
            'basal_metabolism': e.basal_metabolism,
            'body_age': e.body_age,
            'visceral_fat': e.visceral_fat
        } for e in evals]
    })

@app.route('/api/admin/clients/<int:client_id>/gender', methods=['PUT'])
def api_update_client_gender(client_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    data = request.json
    gender = data.get('gender')
    if gender not in ('M', 'F'):
        return jsonify({'error': 'Sexo invalido'}), 400
    client.gender = gender
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/clients/<int:client_id>/personal-info', methods=['PUT'])
def api_update_client_personal_info(client_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    data = request.json
    if 'height' in data and data['height'] not in (None, ''):
        client.height = float(data['height'])
    if 'birthday' in data and data['birthday']:
        try:
            client.birthday = datetime.strptime(data['birthday'], '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Fecha invalida'}), 400
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/clients/<int:client_id>/goals', methods=['PUT'])
def api_update_client_goals(client_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    data = request.json
    for field in ['goal_weight', 'goal_imc', 'goal_body_fat', 'goal_muscle', 'goal_visceral']:
        if field in data and data[field] not in (None, ''):
            setattr(client, field, float(data[field]))
    db.session.commit()
    return jsonify({'success': True})

def client_meets_order_requirement(client):
    """Para distribuidores: debe tener al menos 1 pedido con >=10 puntos de
    volumen desde su ultima evaluacion para poder registrar la siguiente.
    Clientes normales y la primera evaluacion (sin evaluacion previa) no
    tienen candado."""
    if client.client_type not in ('DISTRIBUIDOR', 'CLIENTE_DISTRIBUIDOR'):
        return True, None
    last_eval = Evaluation.query.filter_by(client_id=client.id).order_by(Evaluation.eval_date.desc()).first()
    if not last_eval:
        return True, None
    from datetime import timedelta
    seven_days_ago = date.today() - timedelta(days=7)
    valid_order = Order.query.filter(
        Order.client_id == client.id,
        Order.order_date >= seven_days_ago,
        Order.points_volume >= 10,
        Order.status == 'validado'
    ).first()
    if not valid_order:
        return False, 'El distribuidor necesita al menos 1 pedido con 10 puntos de volumen o mas, validado por el administrador, registrado en los ultimos 7 dias, para poder registrar la siguiente evaluacion.'
    return True, None


@app.route('/api/admin/evaluations', methods=['POST'])
def api_create_evaluation():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    data = request.json
    client_id = data.get('client_id')
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    eval_date = data.get('eval_date')
    ok, msg = client_meets_order_requirement(client)
    if not ok:
        return jsonify({'error': msg}), 400
    try:
        eval_date_obj = datetime.strptime(eval_date, '%Y-%m-%d').date() if eval_date else date.today()
    except ValueError:
        return jsonify({'error': 'Fecha invalida'}), 400
    ev = Evaluation(
        client_id=client_id,
        eval_date=eval_date_obj,
        weight=data.get('weight'),
        imc=data.get('imc'),
        body_fat_pct=data.get('body_fat_pct'),
        muscle_pct=data.get('muscle_pct'),
        basal_metabolism=data.get('basal_metabolism'),
        body_age=data.get('body_age'),
        visceral_fat=data.get('visceral_fat'),
        created_by=session.get('employee_id')
    )
    client.health_views_used = 0
    client.health_views_allowed = 2
    db.session.add(ev)
    db.session.commit()
    return jsonify({'success': True, 'id': ev.id})

@app.route('/admin/registros')
def admin_registros():
    if 'employee_id' not in session:
        return render_template('admin/login.html')
    employee = Employee.query.get(session['employee_id'])
    if not employee or employee.role != 'admin':
        return render_template('admin/login.html')
    rows = Client.query.filter(Client.created_at.isnot(None)).order_by(Client.created_at.desc()).limit(100).all()
    local = lambda d: d - timedelta(hours=6)
    hoy = local(datetime.utcnow()).date()
    items = [{'name': c.name, 'whatsapp': c.whatsapp, 'source': source_label(c), 'when': local(c.created_at)} for c in rows]
    hoy_count = sum(1 for i in items if i['when'].date() == hoy)
    from collections import Counter
    cnt = Counter(i['source'] for i in items)
    resumen = ' · '.join('%s: %d' % (k, v) for k, v in cnt.most_common())
    return render_template('admin/registros.html', items=items, hoy_count=hoy_count, resumen=resumen)

@app.route('/admin/orders')
def admin_orders():
    if 'employee_id' not in session:
        return render_template('admin/login.html')
    employee = Employee.query.get(session['employee_id'])
    if not employee or employee.role != 'admin':
        return render_template('admin/login.html')
    pending_orders = Order.query.filter_by(status='pendiente').order_by(Order.order_date.desc()).all()
    return render_template('admin/orders.html', orders=pending_orders)

@app.route('/api/admin/orders/<int:order_id>/validate', methods=['PUT'])
def api_validate_order(order_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    order = Order.query.get(order_id)
    if not order:
        return jsonify({'error': 'Pedido no encontrado'}), 404
    order.status = 'validado'
    if order.points_volume and order.points_volume >= 10 and order.client:
        order.client.health_views_allowed = (order.client.health_views_allowed or 2) + 2
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/orders/<int:order_id>/reject', methods=['PUT'])
def api_reject_order(order_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    order = Order.query.get(order_id)
    if not order:
        return jsonify({'error': 'Pedido no encontrado'}), 404
    order.status = 'rechazado'
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/evaluations/<int:eval_id>', methods=['PUT'])
def api_update_evaluation(eval_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    ev = Evaluation.query.get(eval_id)
    if not ev:
        return jsonify({'error': 'Evaluacion no encontrada'}), 404
    data = request.json
    eval_date = data.get('eval_date')
    if eval_date:
        try:
            ev.eval_date = datetime.strptime(eval_date, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Fecha invalida'}), 400
    ev.weight = data.get('weight')
    ev.imc = data.get('imc')
    ev.body_fat_pct = data.get('body_fat_pct')
    ev.muscle_pct = data.get('muscle_pct')
    ev.basal_metabolism = data.get('basal_metabolism')
    ev.body_age = data.get('body_age')
    ev.visceral_fat = data.get('visceral_fat')
    db.session.commit()
    return jsonify({'success': True, 'id': ev.id})


@app.route('/api/admin/evaluations/<int:eval_id>', methods=['DELETE'])
def api_delete_evaluation(eval_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    ev = Evaluation.query.get(eval_id)
    if not ev:
        return jsonify({'error': 'Evaluacion no encontrada'}), 404
    db.session.delete(ev)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/api/admin/clients/<int:client_id>/reset-pin', methods=['POST'])
def api_reset_client_pin(client_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    client.pin_hash = None
    db.session.commit()
    return jsonify({'success': True, 'message': 'PIN reiniciado, el cliente creara uno nuevo en su siguiente visita a Mi Salud'})

# ===== ADMIN - GESTIÓN DE EMPLEADOS =====
@app.route('/admin/employees')
def admin_employees():
    if 'employee_id' not in session:
        return redirect(url_for('login'))
    employee = Employee.query.get(session['employee_id'])
    if not employee or employee.role != 'admin':
        return redirect(url_for('login'))
    return render_template('admin/employees.html')

@app.route('/api/admin/employees', methods=['GET'])
def api_get_employees():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    employees = Employee.query.all()
    return jsonify([{
        'id': e.id,
        'name': e.name,
        'email': e.email,
        'role': e.role,
        'active': e.active
    } for e in employees])

@app.route('/api/admin/employees', methods=['POST'])
def api_create_employee():
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    
    data = request.json
    name = data.get('name')
    email = data.get('email')
    password = data.get('password')
    
    if not name or not email or not password:
        return jsonify({'error': 'Todos los campos son requeridos'}), 400
    
    if Employee.query.filter_by(email=email).first():
        return jsonify({'error': 'El correo ya está registrado'}), 400
    
    employee = Employee(
        name=name,
        email=email,
        password=password,
        role='employee',
        active=True
    )
    db.session.add(employee)
    db.session.commit()
    return jsonify({'success': True, 'id': employee.id})

@app.route('/api/admin/employees/<int:employee_id>', methods=['DELETE'])
def api_delete_employee(employee_id):
    if 'employee_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    admin_emp = Employee.query.get(session['employee_id'])
    if not admin_emp or admin_emp.role != 'admin':
        return jsonify({'error': 'No autorizado'}), 401
    
    employee = Employee.query.get(employee_id)
    if not employee:
        return jsonify({'error': 'Empleado no encontrado'}), 404
    if employee.role == 'admin':
        return jsonify({'error': 'No se puede eliminar al administrador'}), 400
    
    db.session.delete(employee)
    db.session.commit()
    return jsonify({'success': True})

@app.route('/employee/login', methods=['GET', 'POST'])
def employee_login():
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        employee = Employee.query.filter_by(email=email, active=True).first()
        if employee and employee.password == password:
            session['employee_id'] = employee.id
            session['employee_role'] = employee.role
            return jsonify({'success': True, 'redirect': url_for('employee_dashboard')})
        return jsonify({'error': 'Credenciales inválidas'}), 401
    return render_template('employee/login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/employee/logout')
def employee_logout():
    session.pop('employee_id', None)
    session.pop('employee_role', None)
    return redirect(url_for('login'))

@app.route('/employee')
def employee_dashboard():
    if 'employee_id' not in session:
        return redirect(url_for('employee_login'))
    return render_template('employee/dashboard.html')

@app.route('/api/client/register-visit', methods=['POST'])
def api_client_register_visit():
    if 'client_id' not in session:
        return jsonify({'error': 'No autorizado'}), 401
    
    data = request.json
    client_id = data.get('client_id')
    
    if not client_id or client_id != session['client_id']:
        return jsonify({'error': 'ID inválido'}), 400
    
    client = Client.query.get(client_id)
    if not client:
        return jsonify({'error': 'Cliente no encontrado'}), 404
    
    # Verificar si ya visitó hoy
    from datetime import date
    if client.last_visit_date == date.today():
        return jsonify({'error': 'Ya registraste tu visita hoy'}), 400
    
    # Registrar visita
    result = client.add_visit('BREAKFAST', None)
    check_achievements(client)
    
    return jsonify({
        'success': True,
        'visits': client.visits,
        'points': client.points,
        'message': f'Visita {client.visits} de 10'
    })
