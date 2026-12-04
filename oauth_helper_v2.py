#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Monzo OAuth Helper v2 - Manual Browser Method
Helps you get OAuth tokens for the Monzo Bank Indigo Plugin
This version gives you a URL to paste into your logged-in browser
"""

import urllib.request
import urllib.parse
import json
from http.server import HTTPServer, BaseHTTPRequestHandler
import sys
import threading

# Configuration
MONZO_AUTH_URL = "https://auth.monzo.com"
MONZO_TOKEN_URL = "https://api.monzo.com/oauth2/token"
REDIRECT_URI = "http://localhost:8080/callback"
PORT = 8080

# Global to store the authorization code
auth_code = None
server_running = True


class CallbackHandler(BaseHTTPRequestHandler):
    """Handle OAuth callback"""
    
    def log_message(self, format, *args):
        """Suppress HTTP server logs"""
        pass
    
    def do_GET(self):
        """Handle GET request with authorization code"""
        global auth_code, server_running
        
        # Parse query parameters
        query = urllib.parse.urlparse(self.path).query
        params = urllib.parse.parse_qs(query)
        
        if 'code' in params:
            auth_code = params['code'][0]
            
            # Success page
            self.send_response(200)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            
            html = """
            <html>
            <head><title>Monzo OAuth Success</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1 style="color: green;">✓ Authorization Successful!</h1>
                <p>You can close this window and return to the terminal.</p>
                <script>setTimeout(function(){ window.close(); }, 2000);</script>
            </body>
            </html>
            """
            self.wfile.write(html.encode())
        else:
            # Error page
            self.send_response(400)
            self.send_header('Content-type', 'text/html')
            self.end_headers()
            
            error = params.get('error', ['Unknown error'])[0]
            html = f"""
            <html>
            <head><title>Monzo OAuth Error</title></head>
            <body style="font-family: sans-serif; text-align: center; padding: 50px;">
                <h1 style="color: red;">✗ Authorization Failed</h1>
                <p>Error: {error}</p>
                <p>Please try again.</p>
            </body>
            </html>
            """
            self.wfile.write(html.encode())


def exchange_code_for_tokens(client_id, client_secret, auth_code):
    """Exchange authorization code for access and refresh tokens"""
    
    data = urllib.parse.urlencode({
        'grant_type': 'authorization_code',
        'client_id': client_id,
        'client_secret': client_secret,
        'redirect_uri': REDIRECT_URI,
        'code': auth_code
    }).encode()
    
    try:
        req = urllib.request.Request(MONZO_TOKEN_URL, data=data, method='POST')
        req.add_header('Content-Type', 'application/x-www-form-urlencoded')
        
        with urllib.request.urlopen(req, timeout=10) as response:
            result = json.loads(response.read().decode())
            return result
            
    except urllib.error.HTTPError as e:
        error_body = e.read().decode()
        print(f"\n❌ Error exchanging code for tokens:")
        print(f"   Status: {e.code}")
        print(f"   Response: {error_body}")
        return None
    except Exception as e:
        print(f"\n❌ Error: {str(e)}")
        return None


def main():
    print("=" * 70)
    print("Monzo OAuth Token Helper v2")
    print("=" * 70)
    print()
    print("This script will help you obtain OAuth tokens for the Monzo Bank")
    print("Indigo plugin.")
    print()
    print("IMPORTANT: Before starting, open https://developers.monzo.com in your")
    print("browser and make sure you're logged in to Monzo!")
    print()
    input("Press ENTER when you're ready to continue...")
    print()
    
    # Get credentials
    client_id = input("Enter your Client ID: ").strip()
    if not client_id:
        print("❌ Client ID is required!")
        sys.exit(1)
    
    client_secret = input("Enter your Client Secret: ").strip()
    if not client_secret:
        print("❌ Client Secret is required!")
        sys.exit(1)
    
    print()
    print("=" * 70)
    print("Step 1: Starting local callback server...")
    print("=" * 70)
    
    # Start HTTP server
    try:
        server = HTTPServer(('', PORT), CallbackHandler)
        server.timeout = 1  # Check for requests every second
        print(f"✓ Server started on http://localhost:{PORT}")
    except OSError as e:
        print(f"❌ Could not start server on port {PORT}")
        print(f"   Error: {e}")
        print(f"   Is another application using port {PORT}?")
        sys.exit(1)
    
    # Build authorization URL
    auth_params = urllib.parse.urlencode({
        'client_id': client_id,
        'redirect_uri': REDIRECT_URI,
        'response_type': 'code',
        'state': 'indigo_plugin'
    })
    
    auth_url = f"{MONZO_AUTH_URL}?{auth_params}"
    
    print()
    print("=" * 70)
    print("Step 2: Authorize in your browser")
    print("=" * 70)
    print()
    print("⚠️  IMPORTANT: Copy this URL and paste it into the SAME browser")
    print("   where you're already logged into Monzo!")
    print()
    print("📋 COPY THIS URL:")
    print()
    print(auth_url)
    print()
    print("=" * 70)
    print()
    print("Instructions:")
    print("1. Copy the URL above")
    print("2. Open your browser where you're logged into Monzo")
    print("3. Paste the URL into the address bar")
    print("4. Press Enter and approve the authorization")
    print("5. You'll be redirected back here automatically")
    print()
    print("Waiting for authorization (timeout: 5 minutes)...")
    print("Press Ctrl+C to cancel")
    print()
    
    # Wait for callback
    timeout_seconds = 300  # 5 minutes
    elapsed = 0
    
    try:
        while auth_code is None and elapsed < timeout_seconds:
            server.handle_request()
            elapsed += 1
            if elapsed % 10 == 0 and auth_code is None:
                print(f"Still waiting... ({elapsed}s / {timeout_seconds}s)")
    except KeyboardInterrupt:
        print("\n\n❌ Cancelled by user")
        server.server_close()
        sys.exit(1)
    
    server.server_close()
    
    if not auth_code:
        print("\n❌ Timeout - no authorization code received")
        print("   Did you paste the URL into your browser and approve?")
        sys.exit(1)
    
    print("✓ Authorization code received!")
    
    print()
    print("=" * 70)
    print("Step 3: Exchanging code for tokens...")
    print("=" * 70)
    print()
    
    # Exchange code for tokens
    tokens = exchange_code_for_tokens(client_id, client_secret, auth_code)
    
    if not tokens:
        print("\n❌ Failed to get tokens")
        sys.exit(1)
    
    if 'error' in tokens:
        print(f"\n❌ Error: {tokens.get('error')}")
        print(f"   Description: {tokens.get('error_description', 'Unknown')}")
        sys.exit(1)
    
    # Success!
    access_token = tokens.get('access_token', '')
    refresh_token = tokens.get('refresh_token', '')
    expires_in = tokens.get('expires_in', 0)
    
    print("✓ Tokens received successfully!")
    print()
    print("=" * 70)
    print("Your OAuth Tokens:")
    print("=" * 70)
    print()
    print("Access Token:")
    print(access_token)
    print()
    print("Refresh Token:")
    print(refresh_token)
    print()
    print(f"Expires In: {expires_in} seconds (~{expires_in // 3600} hours)")
    print()
    print("=" * 70)
    print("Next Steps:")
    print("=" * 70)
    print()
    print("1. Open Indigo")
    print("2. Edit your Monzo Authentication device")
    print("3. Paste the Access Token into the 'Access Token' field")
    print("4. Paste the Refresh Token into the 'Refresh Token' field")
    print("5. Save the device")
    print()
    print("The plugin will automatically refresh these tokens every ~6 hours.")
    print()
    print("⚠️  Keep these tokens secure! They provide access to your Monzo account.")
    print()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n\n❌ Cancelled by user")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ Unexpected error: {str(e)}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
