#!/usr/bin/env python3
"""Gestione degli utenti locali del portale.

Esempi (dalla cartella dell'app):
    python3 manage_users.py add mario --name "Mario Rossi"
    python3 manage_users.py passwd mario
    python3 manage_users.py disable mario
    python3 manage_users.py enable mario
    python3 manage_users.py remove mario
    python3 manage_users.py list

Le password vengono chieste in modo nascosto e salvate solo come hash.
Il file utenti è `users.json` (o il percorso in AUTH_USERS_FILE).
"""
import argparse
import getpass
import re
import sys

from local_users import MIN_PASSWORD_LENGTH, hash_password, load_users, save_users, users_file_path

USERNAME_RE = re.compile(r"^[a-z0-9._@-]{3,64}$")


def ask_password():
    while True:
        pw = getpass.getpass(f"Password (minimo {MIN_PASSWORD_LENGTH} caratteri): ")
        if len(pw) < MIN_PASSWORD_LENGTH:
            print("Password troppo corta.")
            continue
        if getpass.getpass("Ripeti la password: ") != pw:
            print("Le password non coincidono.")
            continue
        return pw


def main(argv=None):
    parser = argparse.ArgumentParser(description="Gestione utenti del portale Timesheet-AI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_add = sub.add_parser("add", help="crea un utente")
    p_add.add_argument("username")
    p_add.add_argument("--name", default="", help="nome visualizzato")
    for cmd in ("passwd", "remove", "disable", "enable"):
        sub.add_parser(cmd).add_argument("username")
    sub.add_parser("list", help="elenca gli utenti")
    args = parser.parse_args(argv)

    users = load_users()
    username = getattr(args, "username", "").strip().lower()

    if args.cmd == "list":
        if not users:
            print(f"Nessun utente in {users_file_path()}")
        for name, u in sorted(users.items()):
            state = "disattivato" if u.get("disabled") else "attivo"
            print(f"{name:<24} {u.get('name', ''):<30} {state}")
        return 0

    if args.cmd == "add":
        if not USERNAME_RE.match(username):
            print("Nome utente non valido: 3-64 caratteri tra lettere minuscole, numeri, . _ @ -")
            return 1
        if username in users:
            print(f"L'utente '{username}' esiste già (usa 'passwd' per cambiare la password).")
            return 1
        users[username] = {"name": args.name or username, "password": hash_password(ask_password())}
        save_users(users)
        print(f"Utente '{username}' creato in {users_file_path()}.")
        return 0

    if username not in users:
        print(f"Utente '{username}' non trovato.")
        return 1

    if args.cmd == "passwd":
        users[username]["password"] = hash_password(ask_password())
        print("Password aggiornata.")
    elif args.cmd == "remove":
        del users[username]
        print(f"Utente '{username}' eliminato.")
    elif args.cmd in ("disable", "enable"):
        users[username]["disabled"] = args.cmd == "disable"
        print(f"Utente '{username}' {'disattivato' if args.cmd == 'disable' else 'riattivato'}.")
    save_users(users)
    print("Effetto immediato: le sessioni aperte di utenti eliminati o disattivati vengono chiuse.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
