#!/usr/bin/env python3
"""Simple helper to mark a user as admin in the MongoDB used by this project.

Usage examples:
  # by email
  python set_admin.py --email user@example.com

  # by user id
  python set_admin.py --id 650d6f7c2f9b3a7d6e5f8a1b

This script reads MONGO_URI and optional MONGO_DBNAME from environment (like the app).
"""
import os
import argparse
from datetime import datetime

# load .env if present so the script works like the app when run locally
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    # dotenv is optional for this script; fall back to environment variables
    pass

from pymongo import MongoClient
from bson.objectid import ObjectId


def get_db():
    uri = os.environ.get('MONGO_URI')
    if not uri:
        raise SystemExit('MONGO_URI environment variable is required')
    client = MongoClient(uri)
    dbname = os.environ.get('MONGO_DBNAME')
    if dbname:
        return client[dbname]
    try:
        return client.get_default_database()
    except Exception:
        return client['badminton']


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--email', help='User email to promote to admin')
    p.add_argument('--id', dest='uid', help='User _id to promote to admin')
    args = p.parse_args()

    if not (args.email or args.uid):
        p.print_help()
        raise SystemExit(1)

    db = get_db()
    users = db.users

    if args.email:
        res = users.update_one({'email': args.email.lower().strip()}, {'$set': {'is_admin': True, 'admin_since': datetime.utcnow()}})
        if res.matched_count:
            print(f"Promoted user with email '{args.email}' to admin")
        else:
            print(f"No user found with email '{args.email}'")
        return

    if args.uid:
        try:
            oid = ObjectId(args.uid)
        except Exception:
            print('Invalid ObjectId for --id')
            raise SystemExit(2)
        res = users.update_one({'_id': oid}, {'$set': {'is_admin': True, 'admin_since': datetime.utcnow()}})
        if res.matched_count:
            print(f"Promoted user with id '{args.uid}' to admin")
        else:
            print(f"No user found with id '{args.uid}'")


if __name__ == '__main__':
    main()
