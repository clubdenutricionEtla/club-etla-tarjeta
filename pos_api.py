"""Conexión con el punto de venta (club-etla-pos).

El POS consulta la tarjeta de un cliente y registra su visita cuando cobra un desayuno.
Solo responde si la petición trae la clave secreta compartida en el encabezado X-POS-Key
(variable de entorno POS_API_KEY). Si POS_API_KEY no está definida, estas rutas no existen.
"""
import hmac
import os
import re
from datetime import date

from flask import Blueprint, jsonify, request, abort

from models import db, Client, check_achievements

pos_api = Blueprint('pos_api', __name__)

PRODUCT_TYPES = {'BREAKFAST', 'TEA', 'ALOE', 'PROTEIN'}


def _authorized():
    key = os.environ.get('POS_API_KEY') or ''
    sent = request.headers.get('X-POS-Key') or ''
    if not key:
        abort(404)
    if not hmac.compare_digest(sent, key):
        abort(403)


def _phone_variants(raw):
    digits = re.sub(r'\D', '', raw or '')
    if len(digits) < 10:
        return []
    last10 = digits[-10:]
    return ['+52' + last10, '+' + digits, '+521' + last10]


def _find_client(raw):
    for v in _phone_variants(raw):
        c = Client.query.filter_by(whatsapp=v).first()
        if c:
            return c
    return None


def _summary(c):
    return {
        'found': True, 'name': c.name, 'visits': c.visits, 'points': c.points,
        'streak': c.current_streak, 'level': c.get_level(),
        'free_breakfast_available': bool(c.free_breakfast_available),
        'visited_today': c.last_visit_date == date.today(),
    }


@pos_api.route('/api/pos/client')
def pos_client():
    _authorized()
    c = _find_client(request.args.get('whatsapp'))
    return jsonify(_summary(c) if c else {'found': False})


@pos_api.route('/api/pos/visit', methods=['POST'])
def pos_visit():
    _authorized()
    data = request.get_json(silent=True) or {}
    c = _find_client(data.get('whatsapp'))
    if not c:
        return jsonify({'found': False, 'registered': False}), 404
    ptype = data.get('product_type') if data.get('product_type') in PRODUCT_TYPES else 'BREAKFAST'
    if c.last_visit_date == date.today():
        return jsonify(dict(_summary(c), registered=False, reason='ya_registrada_hoy'))
    try:
        c.add_visit(ptype, None)
        check_achievements(c)
    except Exception as e:  # la venta del POS nunca debe depender de esto
        db.session.rollback()
        return jsonify({'found': True, 'registered': False, 'error': str(e)[:120]}), 500
    return jsonify(dict(_summary(c), registered=True))
