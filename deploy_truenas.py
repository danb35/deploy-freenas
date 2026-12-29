#!/usr/bin/env python3

"""
Import and activate a SSL/TLS certificate into TrueNAS SCALE
Uses the TrueNAS API to make the change, so everything's properly saved in the config
database and captured in a backup.

Requires paths to the cert (including the any intermediate CA certs) and private key.  
Also requires an API key with appropriate permissions.  If deploying to a
remote TrueNAS system, also requires FQDN of the remote NAS.

The config file contains your API key, so it should only be readable by
root.  Your private key should also only be readable by root, so this script must run 
with root privileges.

Source: https://github.com/danb35/deploy-freenas
"""

import argparse
import os
import time
import configparser
import logging
import re
import sys
import requests
import urllib3
import copy
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from truenas_api_client import Client
from OpenSSL import crypto

parser = argparse.ArgumentParser(description='Import and activate a SSL/TLS certificate into TrueNAS.',exit_on_error=False)
parser.add_argument('-c', '--config', default=(os.path.join(os.path.dirname(os.path.realpath(__file__)),
    'deploy_config')), help='Path to config file, defaults to deploy_config.')
parser.add_argument('label', help='Use the specified config section, default is "deploy"', nargs='?', default='deploy')
try:
  args = parser.parse_args()
except argparse.ArgumentError:
  parser.print_usage()

if os.path.isfile(args.config):
    config = configparser.ConfigParser()
    config.read(args.config)
    try:
      deploy = config[args.label]
    except KeyError:
      print("\nlabel", args.label, "not found in the config file\n")
      sys.exit(1)
else:
    print("Config file", args.config, "does not exist!")
    sys.exit(1)

LOG = deploy.get('log_level',"INFO")
logging.basicConfig (format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
                     handlers=[
                         logging.StreamHandler()
                     ])
logger = logging.getLogger()
logger.setLevel(getattr(logging, LOG.upper(), logging.INFO))

# Initialize variables
CONNECT_PORT = ""
CONNECT_PORT = deploy.get('connect_port', "")
CONNECT_PORT_HTTP = deploy.get('connect_port_http', "")
if CONNECT_PORT != "":
    CONNECT_PORT = ":" + CONNECT_PORT
if CONNECT_PORT_HTTP != "":
    CONNECT_PORT_HTTP = ":" + CONNECT_PORT_HTTP
API_KEY = deploy.get('api_key')
PROTOCOL = deploy.get('protocol', "ws")
CONNECT_HOST = deploy.get('connect_host', "localhost")
VERIFY_SSL = deploy.getboolean('verify_ssl', fallback=True)
if not VERIFY_SSL:
    # Certificate verification was disabled on purpose; don't flood the log
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
PRIVATEKEY_PATH = deploy.get('privkey_path')
FULLCHAIN_PATH = deploy.get('fullchain_path')
UI_CERTIFICATE_ENABLED = deploy.getboolean('ui_certificate_enabled', fallback=True)
FTP_ENABLED = deploy.getboolean('ftp_enabled', fallback=False)
APPS_ENABLED = deploy.getboolean('apps_enabled', fallback=False)
APPS_ONLY_MATCHING_SAN = deploy.getboolean('apps_only_matching_san', fallback=False)
DELETE_OLD_CERTS = deploy.getboolean('delete_old_certs', fallback=False)
CERT_BASE_NAME = deploy.get('cert_base_name', 'letsencrypt')
now = datetime.now()
cert_name = CERT_BASE_NAME + "-%s-%s-%s-%s" %(now.year, now.strftime('%m'), now.strftime('%d'), ''.join(c for c in now.strftime('%X') if
c.isdigit()))

# Validate that API_KEY is set and contains at least 66 characters.  Keys may be
# longer if at least 10 keys have been issued by the target system.
if len(API_KEY) < 66:
    logger.critical("Invalid or empty API key")
    sys.exit(1)

def validate_file(path, description):
    if not os.path.isfile(path):
        logger.critical(f"{description} file must exist!")
        sys.exit(1)

# Make sure fullchain and key files exist
validate_file(PRIVATEKEY_PATH, "Private key")
validate_file(FULLCHAIN_PATH, "Full chain")

# Load cert/key
def read_file(path, description):
    try:
        with open(path, 'r') as file:
            return file.read()
    except Exception as e:
        logger.critical(f"Error reading {description}: {e}")
        sys.exit(1)

priv_key = read_file(PRIVATEKEY_PATH, "Private key")
full_chain = read_file(FULLCHAIN_PATH, "Full chain")

# Validate that leaf cert matches private key
def extract_leaf_certificate(fullchain_pem):
    """Extract the first certificate (leaf) from a full chain PEM file."""
    certs = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", 
                       fullchain_pem, re.DOTALL)
    if not certs:
        raise ValueError("No valid certificate found in the provided PEM data.")
    return certs[0]  # Return the first certificate (leaf)

def validate_cert_key_pair(cert_pem, key_pem):
    """Validate that the certificate's public key matches the private key."""
    leaf_cert_pem = extract_leaf_certificate(cert_pem)

    # Load the extracted leaf certificate and key
    cert_obj = crypto.load_certificate(crypto.FILETYPE_PEM, leaf_cert_pem)
    key_obj = crypto.load_privatekey(crypto.FILETYPE_PEM, key_pem)

    # Verify that the certificate's public key matches the private key
    try:
        return cert_obj.get_pubkey().to_cryptography_key().public_numbers() == \
               key_obj.to_cryptography_key().public_key().public_numbers()
    except Exception as e:
        logger.error(f"Validation error: {e}")
        return False

if validate_cert_key_pair(full_chain, priv_key):
    logger.info("✅ Certificate and private key match.")
else:
    logger.critical("❌ Certificate and private key do not match.")
    sys.exit(1)

# Determine API path
# TrueNAS 25.04 and later return a JSON list of versions from /api/versions, and the
# API endpoint is ws/wss://CONNECT_HOST/api/current.
# Earlier versions don't have /api/versions; their web server redirects unknown paths
# to the web UI at /ui/.  For those the endpoint is ws/wss://CONNECT_HOST/websocket.
# Anything else (TLS or connection error, 403, 502, etc.) says nothing about the
# version, so stop rather than guess.
# The probe uses the same transport as the API connection: HTTPS on connect_port
# (honouring verify_ssl) for wss, plain HTTP on connect_port_http for ws.
if PROTOCOL == "wss":
    versions_url = f"https://{CONNECT_HOST}{CONNECT_PORT}/api/versions"
else:
    versions_url = f"http://{CONNECT_HOST}{CONNECT_PORT_HTTP}/api/versions"

def detect_api_path(url):
    """Return the API path for the target system, or raise if it can't be determined."""
    logger.debug(f"Probing API versions at {url}")
    response = requests.get(url, timeout=10, verify=VERIFY_SSL)

    # Check this before the status: only the redirect matters, not the UI page itself
    redirected_to_ui = bool(response.history) and \
        (urlsplit(response.url).path + "/").startswith("/ui/")
    if redirected_to_ui or response.status_code == 404:
        logger.info("No /api/versions on this system; using the API for TrueNAS 24.10 and earlier.")
        return "/websocket"

    response.raise_for_status()
    data = response.json()
    if not (isinstance(data, list) and all(isinstance(v, str) and v.startswith("v") for v in data)):
        raise ValueError(f"unexpected response: {data}")
    logger.debug(f"✅ Valid versions received: {data}")
    return "/api/current"

try:
    API_PATH = detect_api_path(versions_url)
except Exception as e:
    logger.critical(f"❌ Could not determine the API version from {versions_url}: {e}")
    if isinstance(e, requests.exceptions.SSLError):
        logger.critical("The certificate could not be verified. If it was issued by a private CA, set the "
                        "REQUESTS_CA_BUNDLE environment variable to your CA bundle.")
    sys.exit(1)
logger.debug(f"API path is {API_PATH}")

# 
# Connect to API
# 

# Steps that failed after the certificate was imported.  Later steps still run, but
# the script exits with an error so the calling ACME client knows something failed.
failures = []

with Client(
    uri=f"{PROTOCOL}://{CONNECT_HOST}{CONNECT_PORT}{API_PATH}",
    verify_ssl=VERIFY_SSL
) as c:
    result=c.call("auth.login_with_api_key", API_KEY)
    if result==False:
        logger.critical("Failed to authenticate!")
        sys.exit(1)
    # Import the certificate
    args = {"name": cert_name, "certificate": full_chain, "privatekey": priv_key, "create_type": "CERTIFICATE_CREATE_IMPORTED"}
    try:
        cert = c.call("certificate.create", args, job=True)
        logger.debug(cert)
        logger.info(f"Certificate {cert_name} imported.")
    except Exception as e:
        logger.critical(f"Certificate import failed: {e}")
        sys.exit(1)
    cert_id = cert["id"]
    if UI_CERTIFICATE_ENABLED==True:
        # Update the UI to use the new cert
        args = {"ui_certificate": cert_id}
        try:
            result = c.call("system.general.update", args)
            logger.debug(result)
            logger.info(f"UI certificate updated to {cert_name}")
        except Exception as e:
            logger.error(f"Failed to update UI certificate: {e}")
            failures.append("UI certificate")
    else:
        logger.info("Not setting UI cert because ui_certificate_enabled is false.")
  
    if FTP_ENABLED==True:
        # Update the FTP service to use the new cert
        args = {"ssltls_certificate": cert_id}
        try:
            result = c.call("ftp.update", args)
            logger.debug(result)
            logger.info(f"FTP cert updated to {cert_name}")
        except Exception as e:
            logger.error(f"Failed to update FTP certificate: {e}")
            failures.append("FTP certificate")
    else:
        logger.info("Not setting FTP cert because ftp_enabled is false.")
    
    if APPS_ENABLED==True:
        # Update apps.  Any app whose configuration includes "ix_certificates" where
        # that dictionary includes any content are updated to use the cert we just
        # uploaded.  This should mean any catalog apps for which a certificate has been
        # configured.
        apps = c.call("app.query")
        logger.debug(apps)
        for app in apps:
            app_config = c.call("app.config", (app["id"]))
            logger.debug(app_config)
            if 'ix_certificates' in app_config and app_config['ix_certificates']:
                try:
                    logger.info(f"Updating application {app['id']}.")

                    # Prevent existing config from being overwritten by just 
                    # duplicating it
                    existing_config = app_config["network"]
                    logger.debug("Existing config: %r", existing_config)

                    new_config = copy.deepcopy(existing_config)
                    new_config["certificate_id"] = cert_id
                    logger.debug("New config: %r", new_config)

                    values = {"network": new_config}

                    job = c.call("app.update", app["id"], {"values": values}, job='RETURN')
                    # Ugly access to protected attributes. Is there a better way?
                    with job.client._jobs_lock:
                        cjob = job.client._jobs[job.job_id]
                    for i in range(120):
                        state = cjob['state']
                        logger.debug(f"Waiting for update of {app['id']}. State: "+state)
                        if state in ('SUCCESS', 'FAILED', 'ABORTED'):
                            break
                        c.ping()
                        job.event.wait(5.0)
                    else:
                        logger.error(f"Giving up waiting for update of {app['id']}.")
                    result = job.result()
                    logger.debug(result)
                    logger.info(f"App {app['id']} updated to {cert_name}")
                except Exception as e:
                    logger.error(f"Failed to update {app['id']}: {e}")
                    failures.append(f"app {app['id']}")
            else:
                logger.info(f"App {app['id']} not updated.")
    else:
        logger.info("Not setting app certificates because apps_enabled is false.")
            
    if DELETE_OLD_CERTS==True:
        # Delete old certs.  Any existing certs whose name start with CERT_BASE_NAME
        # that aren't what we just uploaded are deleted.  Certs with different names
        # are ignored.  The Force flag isn't used, so attempts to delete a cert that's
        # in use will cause the script to fail.
        certs = c.call("certificate.query")
        for cert in certs:
            name = cert['name']
            if name.startswith(CERT_BASE_NAME) and cert['id'] != cert_id:
                logger.info(f"Deleting cert {name}")
                try:
                    c.call("certificate.delete", cert['id'], job=True)
                except Exception as e:
                    logger.error(f"Deleting cert {name} failed: {e}")
                    failures.append(f"deleting cert {name}")
            else:
                logger.info(f"Not deleting cert {name}")
    else:
        logger.info("Not deleting old certs because delete_old_certs is false.")

    # Restart the UI
    c.call("system.general.ui_restart")
    logger.info("Restarting web UI.")

if failures:
    logger.critical(f"deploy_truenas finished with errors: {', '.join(failures)}")
    sys.exit(1)

logger.info("deploy_truenas finished.")
