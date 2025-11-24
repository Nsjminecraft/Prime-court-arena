import os
from datetime import datetime, timedelta
from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for, session, flash
from werkzeug.security import generate_password_hash, check_password_hash
from pymongo import MongoClient
import stripe
from bson.objectid import ObjectId

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'dev-secret')

# MongoDB setup
MONGO_URI = os.environ.get('MONGO_URI')
if not MONGO_URI:
    raise RuntimeError('MONGO_URI not set in environment (see .env.example)')

client = MongoClient(MONGO_URI)
# Prefer explicit DB name from env, otherwise try to read default DB from URI
MONGO_DBNAME = os.environ.get('MONGO_DBNAME')
if MONGO_DBNAME:
    db = client[MONGO_DBNAME]
else:
    try:
        # if the URI contains a database name, this will return it
        db = client.get_default_database()
    except Exception:
        # fallback to a sensible default when no DB name provided in URI
        db = client['badminton']

users = db.users
bookings = db.bookings

# Stripe setup
stripe.api_key = os.environ.get('STRIPE_SECRET_KEY')
STRIPE_PUBLISHABLE_KEY = os.environ.get('STRIPE_PUBLISHABLE_KEY')
DOMAIN = os.environ.get('DOMAIN', 'http://localhost:5000')
DEFAULT_CURRENCY = os.environ.get('DEFAULT_CURRENCY', 'cad').lower()

COURTS = ['Court 1', 'Court 2', 'Court 3']

def current_user():
    uid = session.get('user_id')
    if not uid:
        return None
    return users.find_one({'_id': ObjectId(uid)})


@app.context_processor
def inject_now():
    """Inject commonly used values into templates."""
    return {
        'now': datetime.utcnow(),
        'current_year': datetime.utcnow().year,
        'current_user': current_user(),
        'DEFAULT_CURRENCY': DEFAULT_CURRENCY,
        'COMPANY_NAME': os.environ.get('COMPANY_NAME', 'PrimeCourt Arena')
    }


def admin_required(fn):
    from functools import wraps

    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user or not user.get('is_admin'):
            flash('Admin access required')
            return redirect(url_for('login'))
        return fn(*args, **kwargs)

    return wrapper

@app.route('/')
def index():
    # compute most-booked courts across locations (group by location + court)
    try:
        pipeline = [
            {'$group': {'_id': {'location_id': '$location.id', 'location_name': '$location.name', 'court': '$court'}, 'count': {'$sum': 1}}},
            {'$sort': {'count': -1}},
            {'$limit': 6}
        ]
        agg = list(bookings.aggregate(pipeline))
        popular = []
        for a in agg:
            key = a.get('_id', {})
            popular.append({
                'court': key.get('court') or 'Unknown',
                'location_name': key.get('location_name') or '',
                'location_id': key.get('location_id') or '',
                'count': int(a.get('count', 0))
            })
        # fallback: if no aggregated data, show default courts
        if not popular:
            for c in COURTS:
                popular.append({'court': c, 'location_name': '', 'location_id': '', 'count': 0})
    except Exception:
        # in case of any DB issues, fall back to defaults
        popular = [{'court': c, 'location_name': '', 'location_id': '', 'count': 0} for c in COURTS]

    return render_template('index.html', popular_courts=popular)

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        email = request.form['email'].lower().strip()
        password = request.form['password']
        confirm = request.form.get('confirm_password', '')
        if password != confirm:
            flash('Passwords do not match')
            return redirect(url_for('signup'))
        if users.find_one({'email': email}):
            flash('Email already registered')
            return redirect(url_for('signup'))
        pw_hash = generate_password_hash(password)
        # allow optional admin creation with ADMIN_SECRET
        is_admin = False
        admin_code = request.form.get('admin_code')
        if admin_code and os.environ.get('ADMIN_SECRET') and admin_code == os.environ.get('ADMIN_SECRET'):
            is_admin = True

        res = users.insert_one({'email': email, 'password': pw_hash, 'created_at': datetime.utcnow(), 'is_admin': is_admin})
        session['user_id'] = str(res.inserted_id)
        return redirect(url_for('dashboard'))
    return render_template('signup.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form['email'].lower().strip()
        password = request.form['password']
        user = users.find_one({'email': email})
        if not user or not check_password_hash(user['password'], password):
            flash('Invalid credentials')
            return redirect(url_for('login'))
        session['user_id'] = str(user['_id'])
        return redirect(url_for('dashboard'))
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('index'))

@app.route('/dashboard')
def dashboard():
    user = current_user()
    if not user:
        return redirect(url_for('login'))
    raw = list(bookings.find({'user_id': user['_id']}))
    # serialize bookings for template (string id and formatted start)
    user_bookings = []
    for b in raw:
        user_bookings.append({
            'id': str(b['_id']),
            'court': b.get('court'),
            'start_str': b.get('start').strftime('%Y-%m-%d %H:%M') if b.get('start') else '',
            'paid': b.get('paid', False),
        })
    return render_template('dashboard.html', bookings=user_bookings, user=user)

@app.route('/book', methods=['GET', 'POST'])
def book():
    user = current_user()
    if not user:
        return redirect(url_for('login'))
    if request.method == 'POST':
        court = request.form['court']
        date = request.form['date']  # expected YYYY-MM-DD
        time = request.form['time']  # expected HH:MM
        location_id = request.form.get('location')
        if not location_id:
            flash('Please select a PrimeCourt Arena location')
            return redirect(url_for('book'))
        loc = None
        try:
            loc = db.locations.find_one({'_id': ObjectId(location_id)})
        except Exception:
            loc = None
        if not loc:
            flash('Selected location not found')
            return redirect(url_for('book'))

        start = datetime.fromisoformat(date + 'T' + time)

        # slot length: 60 minutes (1 hour)
        slot_minutes = 60
        end = start + timedelta(minutes=slot_minutes)

        # server-side validation: ensure booking is within location open/close (consider per-day overrides)
        if loc:
            # check for per-day override
            day_str = start.date().isoformat()
            override = db.location_hours.find_one({'location_id': str(loc['_id']), 'date': day_str})
            open_time = override.get('open_time') if override and override.get('open_time') else loc.get('open_time', '08:00')
            close_time = override.get('close_time') if override and override.get('close_time') else loc.get('close_time', '22:00')
        else:
            open_time = '08:00'
            close_time = '22:00'

        # convert open/close into datetimes for the same date
        open_dt = datetime.fromisoformat(date + 'T' + open_time)
        close_dt = datetime.fromisoformat(date + 'T' + close_time)

        if not (start >= open_dt and end <= close_dt):
            flash(f'Chosen time {time} not within location open hours ({open_time} - {close_time})')
            return redirect(url_for('book'))

    # prevent double-booking: check overlapping bookings for same court and location
        # validate selected court belongs to location and capture sport
        loc_courts = loc.get('courts', []) if loc else []
        selected_court = None
        selected_sport = None
        for c in loc_courts:
            if c.get('name') == court:
                selected_court = c.get('name')
                selected_sport = c.get('sport')
                break
        if not selected_court:
            flash('Selected court not available at this location')
            return redirect(url_for('book'))

        loc_id_str = str(loc['_id']) if loc else None
        overlap_query = {
            'court': court,
            'location.id': loc_id_str,
            '$or': [
                {'start': {'$lt': end}, 'end': {'$gt': start}},
            ]
        }
        existing = bookings.find_one(overlap_query)
        if existing:
            flash('Selected court/time is already booked. Please choose another slot.')
            return redirect(url_for('book'))

        # compute amount from location price_per_hour (fall back to 10.00)
        try:
            price = float(loc.get('price_per_hour')) if loc and loc.get('price_per_hour') is not None else float(os.environ.get('DEFAULT_PRICE', '10.00'))
        except Exception:
            price = float(os.environ.get('DEFAULT_PRICE', '10.00'))

        booking_doc = {
            'user_id': user['_id'],
            'court': selected_court,
            'sport': selected_sport,
            'start': start,
            'end': end,
            'created_at': datetime.utcnow(),
            'paid': False,
            'location': {
                'id': loc_id_str,
                'name': loc.get('name') if loc else None,
                'address': loc.get('address') if loc else None,
            } if loc else None,
        }
        bres = bookings.insert_one(booking_doc)
        booking_id = str(bres.inserted_id)

        # Create Stripe Checkout Session
        try:
            # amount is price-per-hour * 100 (cents) * hours (1)
            amount = int(round(price * 100 * (slot_minutes/60)))

            checkout_session = stripe.checkout.Session.create(
                payment_method_types=['card'],
                mode='payment',
                line_items=[{
                    'price_data': {
                        'currency': DEFAULT_CURRENCY,
                        'product_data': {'name': f'Booking {court} on {date} {time}'},
                        'unit_amount': amount,
                    },
                    'quantity': 1,
                }],
                success_url=f"{DOMAIN}/success?session_id={{CHECKOUT_SESSION_ID}}&booking_id={booking_id}",
                cancel_url=f"{DOMAIN}/dashboard",
            )
        except Exception as e:
            flash('Payment initialization failed: ' + str(e))
            return redirect(url_for('dashboard'))
        # store session id -> booking mapping
        bookings.update_one({'_id': ObjectId(booking_id)}, {'$set': {'checkout_session_id': checkout_session['id']}})
        return redirect(checkout_session.url)

    # GET: provide locations and date limits
    raw_locs = list(db.locations.find())
    locations = []
    for loc in raw_locs:
        locations.append({
            'id': str(loc['_id']),
            'name': loc.get('name'),
            'city': loc.get('city'),
            'open_time': loc.get('open_time', '08:00'),
            'close_time': loc.get('close_time', '22:00'),
            'price_per_hour': loc.get('price_per_hour', float(os.environ.get('DEFAULT_PRICE', '10.00'))),
            'courts': loc.get('courts', [{'name': c, 'sport': 'badminton'} for c in COURTS])
        })

    min_date = datetime.utcnow().date()
    max_date = (min_date + timedelta(days=30))
    return render_template('book.html', publishable_key=STRIPE_PUBLISHABLE_KEY, locations=locations, min_date=min_date.isoformat(), max_date=max_date.isoformat())


@app.route('/support')
def support():
    return render_template('support.html')


@app.route('/admin')
@admin_required
def admin_index():
    # show summary: bookings and locations (enriched)
    raw_bookings = list(bookings.find().sort('created_at', -1).limit(200))
    enriched = []
    for b in raw_bookings:
        user = None
        try:
            user = users.find_one({'_id': b.get('user_id')})
        except Exception:
            user = None
        enriched.append({
            'id': str(b.get('_id')),
            'court': b.get('court'),
            'start_str': b.get('start').strftime('%Y-%m-%d') if b.get('start') else '',
            'time_str': b.get('start').strftime('%H:%M') if b.get('start') else '',
            'user_email': user.get('email') if user else None,
            'location': b.get('location') or {},
            'paid': b.get('paid', False),
        })
    locs = list(db.locations.find())
    return render_template('admin/index.html', bookings=enriched, locations=locs)


@app.route('/admin/locations', methods=['GET', 'POST'])
@admin_required
def admin_locations():
    if request.method == 'POST':
        # if loc_id present -> update times
        loc_id = request.form.get('loc_id')
        if loc_id:
            try:
                oid = ObjectId(loc_id)
                # if adding a new court to an existing location
                new_court_name = request.form.get('new_court_name')
                new_court_sport = request.form.get('new_court_sport')
                if new_court_name:
                    court_obj = {'name': new_court_name, 'sport': new_court_sport or 'badminton'}
                    db.locations.update_one({'_id': oid}, {'$push': {'courts': court_obj}})
                    flash('New court added')
                else:
                    open_time = request.form.get('open_time')
                    close_time = request.form.get('close_time')
                    update = {'open_time': open_time, 'close_time': close_time}
                    price = request.form.get('price_per_hour')
                    if price:
                        try:
                            update['price_per_hour'] = float(price)
                        except Exception:
                            pass
                    db.locations.update_one({'_id': oid}, {'$set': update})
                    flash('Location times updated')
            except Exception:
                flash('Invalid location id')
            return redirect(url_for('admin_locations'))

        # otherwise create new location (with optional open/close times and price)
        name = request.form['name']
        address = request.form['address']
        city = request.form.get('city')
        country = request.form.get('country')
        open_time = request.form.get('open_time') or '08:00'
        close_time = request.form.get('close_time') or '22:00'
        price_per_hour = request.form.get('price_per_hour')
        loc_doc = {'name': name, 'address': address, 'city': city, 'country': country, 'open_time': open_time, 'close_time': close_time, 'created_at': datetime.utcnow()}
        if price_per_hour:
            try:
                loc_doc['price_per_hour'] = float(price_per_hour)
            except Exception:
                loc_doc['price_per_hour'] = float(os.environ.get('DEFAULT_PRICE', '10.00'))
        # collect optional courts from form (multiple inputs named court_name / court_sport)
        court_names = request.form.getlist('court_name')
        court_sports = request.form.getlist('court_sport')
        courts = []
        for i, cn in enumerate(court_names):
            if not cn.strip():
                continue
            sport = (court_sports[i] if i < len(court_sports) else 'badminton') or 'badminton'
            courts.append({'name': cn.strip(), 'sport': sport})
        if courts:
            loc_doc['courts'] = courts
        db.locations.insert_one(loc_doc)
        flash('Location added')
        return redirect(url_for('admin_locations'))
    locs = list(db.locations.find())
    return render_template('admin/locations.html', locations=locs)


@app.route('/admin/calendar', methods=['GET'])
@admin_required
def admin_calendar():
    import calendar as _cal
    # optional filters
    loc_id = request.args.get('location')
    month = request.args.get('month')  # YYYY-MM
    today = datetime.utcnow().date()
    if month:
        year, mon = map(int, month.split('-'))
    else:
        year = today.year
        mon = today.month

    cal = _cal.Calendar()
    month_days = list(cal.itermonthdays4(year, mon))  # tuples (y,m,d,weekday)

    # build weeks as lists of day dicts (or None)
    weeks = []
    week = []
    for y, m, d, wd in month_days:
        if m != mon:
            week.append(None)
        else:
            day_date = datetime(y, m, d).date()
            week.append({'day': d, 'iso': day_date.isoformat()})
        if len(week) == 7:
            weeks.append(week)
            week = []
    if week:
        while len(week) < 7:
            week.append(None)
        weeks.append(week)

    # fetch bookings for the month (optionally filter by location)
    start_month = datetime(year, mon, 1)
    if mon == 12:
        end_month = datetime(year + 1, 1, 1)
    else:
        end_month = datetime(year, mon + 1, 1)

    q = {'start': {'$gte': start_month, '$lt': end_month}}
    if loc_id:
        q['location.id'] = loc_id

    raw = list(bookings.find(q))
    bookings_by_date = {}
    for b in raw:
        d = b.get('start').date().isoformat()
        bookings_by_date.setdefault(d, []).append({
            'id': str(b.get('_id')),
            'court': b.get('court'),
            'time_str': b.get('start').strftime('%H:%M') if b.get('start') else '',
            'user_email': None
        })
        try:
            u = users.find_one({'_id': b.get('user_id')})
            bookings_by_date[d][-1]['user_email'] = u.get('email') if u else None
        except Exception:
            pass

    # load locations and overrides for days in month
    locations = list(db.locations.find())
    overrides = {}
    if loc_id:
        for oh in db.location_hours.find({'location_id': loc_id, 'date': {'$gte': start_month.date().isoformat(), '$lt': end_month.date().isoformat()}}):
            overrides[oh['date']] = {'open_time': oh.get('open_time'), 'close_time': oh.get('close_time')}

    return render_template('admin/calendar.html', weeks=weeks, bookings_by_date=bookings_by_date, locations=locations, selected_location=loc_id or '', month_value=f"{year:04d}-{mon:02d}", overrides=overrides)


@app.route('/admin/location_hours', methods=['POST'])
@admin_required
def set_location_hours():
    location_id = request.form.get('location_id')
    date = request.form.get('date')
    open_time = request.form.get('open_time')
    close_time = request.form.get('close_time')
    if not location_id or not date:
        flash('Missing parameters')
        return redirect(url_for('admin_calendar'))
    db.location_hours.update_one({'location_id': location_id, 'date': date}, {'$set': {'open_time': open_time, 'close_time': close_time}}, upsert=True)
    flash('Location hours updated')
    return redirect(url_for('admin_calendar', location=location_id, month=request.args.get('month')))

@app.route('/success')
def success():
    session_id = request.args.get('session_id')
    booking_id = request.args.get('booking_id')
    if not session_id or not booking_id:
        flash('Missing parameters')
        return redirect(url_for('dashboard'))

    try:
        s = stripe.checkout.Session.retrieve(session_id)
    except Exception:
        flash('Could not verify payment')
        return redirect(url_for('dashboard'))

    if s.payment_status == 'paid':
        bookings.update_one({'_id': ObjectId(booking_id)}, {'$set': {'paid': True, 'payment_intent': s.payment_intent}})
        return render_template('success.html')
    else:
        flash('Payment not completed')
        return redirect(url_for('dashboard'))

@app.route('/cancel_booking/<bid>', methods=['POST'])
def cancel_booking(bid):
    user = current_user()
    if not user:
        return redirect(url_for('login'))
    b = bookings.find_one({'_id': ObjectId(bid)})
    if not b or b['user_id'] != user['_id']:
        flash('Booking not found')
        return redirect(url_for('dashboard'))
    bookings.delete_one({'_id': ObjectId(bid)})
    flash('Booking canceled')
    return redirect(url_for('dashboard'))

if __name__ == '__main__':
    app.run(debug=True)
