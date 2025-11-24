# Badminton Court Booking (minimal)

Minimal Flask app for court bookings with MongoDB Atlas and Stripe Checkout.

Features
- Account creation (signup/login)
- Create bookings for courts
- Stripe Checkout integration for payment
- MongoDB Atlas for data storage
- Mobile-friendly HTML/CSS

Quick start
1. Copy `.env.example` to `.env` and set your values (SECRET_KEY, MONGO_URI, STRIPE keys, DOMAIN).
2. Create and activate a virtualenv, then install requirements:

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

3. Run the app:

```bash
export FLASK_APP=app.py
export FLASK_ENV=development
flask run
```

4. Open http://localhost:5000

Notes
- This is a minimal scaffold. Before deploying to production add: input validation, HTTPS, Stripe webhooks, rate limiting, availability checks, and stronger auth.
