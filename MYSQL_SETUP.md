# Setting up real MySQL (Windows)

This installs actual MySQL Server from Oracle — not MariaDB, not SQLite.
`db.py` talks to it using `mysql-connector-python`, MySQL's own official
Python driver.

## 1. Install MySQL Server

1. Download the installer: **https://dev.mysql.com/downloads/installer/**
   (choose "Windows (x86, 32-bit), MSI Installer" — despite the name it
   installs 64-bit MySQL too; pick the larger ~450MB bundle, not the tiny
   web-installer, so it works offline mid-install)
2. Run it → choose **"Developer Default"** setup type (or "Server only" if
   you don't want Workbench/other tools)
3. Let it install **MySQL Server** + **MySQL Workbench** (a free GUI you'll
   want later to browse your trade history visually)
4. On the "Accounts and Roles" step: set a **root password** — write it
   down somewhere safe, you'll need it once now
5. Leave the port at the default **3306** unless you have something else
   already using it
6. Finish the wizard — it starts MySQL as a Windows service automatically
   (so it'll keep running in the background after install, including on
   reboot, unless you change that)

## 2. Create the database and a dedicated user

Open **MySQL Workbench** (or "MySQL Command Line Client" from the Start
menu), connect using the root password from step 1, and run:

```sql
CREATE DATABASE dhan_agent;
CREATE USER 'dhan_user'@'localhost' IDENTIFIED BY 'choose_a_real_password_here';
GRANT ALL PRIVILEGES ON dhan_agent.* TO 'dhan_user'@'localhost';
FLUSH PRIVILEGES;
```

Don't reuse your MySQL root password for `dhan_user` — pick a different one
specifically for this.

## 3. Fill in `.env`

```
DB_BACKEND=mysql
DB_HOST=localhost
DB_PORT=3306
DB_USER=dhan_user
DB_PASSWORD=choose_a_real_password_here
DB_NAME=dhan_agent
```

## 4. Install the Python driver

```powershell
pip install -r requirements.txt
```

(`mysql-connector-python` is included in `requirements.txt` already.)

## 5. Verify

```powershell
python check_setup.py
```

This now checks your database connection too, not just Dhan credentials.
You should see:

```
Checking database connection...
  DB_BACKEND = mysql
  ✅ Connected to MySQL at localhost:3306, database 'dhan_agent' — tables ready.
```

If it fails, the error tells you what's wrong (server not running, wrong
password, database/user not created yet) — it never prints your actual
password.

## 6. Confirm it's really being used

Run `server.py`, click **Start Agent**, let it place at least one paper
trade, then in MySQL Workbench:

```sql
USE dhan_agent;
SELECT * FROM signals ORDER BY id DESC LIMIT 10;
SELECT * FROM trades ORDER BY id DESC LIMIT 10;
```

You should see rows appearing there in real time as the agent runs — that's
your proof it's genuinely writing to MySQL, not falling back to anything
else.
