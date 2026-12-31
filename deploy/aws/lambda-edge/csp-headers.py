"""
Lambda@Edge — Content-Security-Policy header injection

Runs on ORIGIN RESPONSE to set CSP headers based on request URI.
Deployed to us-east-1 (CloudFront requirement).

Policies sourced from vercel.json (7 variants).
"""

import re

# ---------------------------------------------------------------------------
# CSP policies — exact strings from vercel.json
# ---------------------------------------------------------------------------

CSP_POLICIES = {
    "admin": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://checkout.razorpay.com https://cdn.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.clarity.ms https://scripts.clarity.ms https://cdn.jsdelivr.net https://cdn.sheetjs.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com https://checkout.razorpay.com https://cdn.razorpay.com https://www.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://*.clarity.ms https://www.clarity.ms https://scripts.clarity.ms https://files.rcsb.org https://models.rcsb.org https://pubchem.ncbi.nlm.nih.gov https://genome.ucsc.edu http://localhost:8001 http://127.0.0.1:8001; frame-src 'self' blob: https://checkout.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.youtube.com https://www.youtube-nocookie.com; media-src 'self' https: data: blob:; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self' https://formspree.io; manifest-src 'self'; frame-ancestors 'none'"
    ),
    "primer": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://checkout.razorpay.com https://cdn.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.clarity.ms https://scripts.clarity.ms https://cdn.jsdelivr.net https://cdn.sheetjs.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com https://checkout.razorpay.com https://cdn.razorpay.com https://www.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://*.clarity.ms https://www.clarity.ms https://scripts.clarity.ms https://files.rcsb.org https://models.rcsb.org https://pubchem.ncbi.nlm.nih.gov https://genome.ucsc.edu http://localhost:8001 http://127.0.0.1:8001; frame-src 'self' blob: https://checkout.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.youtube.com https://www.youtube-nocookie.com; media-src 'self' https: data: blob:; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self' https://formspree.io; manifest-src 'self'; frame-ancestors 'none'"
    ),
    "demo": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://checkout.razorpay.com https://cdn.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.clarity.ms https://scripts.clarity.ms https://cdn.jsdelivr.net https://cdn.sheetjs.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com https://checkout.razorpay.com https://cdn.razorpay.com https://www.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://*.clarity.ms https://www.clarity.ms https://scripts.clarity.ms https://files.rcsb.org https://models.rcsb.org https://pubchem.ncbi.nlm.nih.gov https://genome.ucsc.edu http://localhost:8001 http://127.0.0.1:8001; frame-src 'self' blob: https://checkout.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.youtube.com https://www.youtube-nocookie.com; media-src 'self' https: data: blob:; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self' https://formspree.io; manifest-src 'self'; frame-ancestors 'none'"
    ),
    "docking": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://checkout.razorpay.com https://cdn.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.clarity.ms https://scripts.clarity.ms https://cdn.jsdelivr.net https://cdn.sheetjs.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com https://checkout.razorpay.com https://cdn.razorpay.com https://www.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://*.clarity.ms https://www.clarity.ms https://scripts.clarity.ms https://files.rcsb.org https://models.rcsb.org https://pubchem.ncbi.nlm.nih.gov https://genome.ucsc.edu http://localhost:8001 http://127.0.0.1:8001; frame-src 'self' blob: https://checkout.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.youtube.com https://www.youtube-nocookie.com; media-src 'self' https: data: blob:; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self' https://formspree.io; manifest-src 'self'; frame-ancestors 'none'"
    ),
    "index": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://checkout.razorpay.com https://cdn.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.clarity.ms https://scripts.clarity.ms https://cdn.jsdelivr.net https://cdn.sheetjs.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com https://checkout.razorpay.com https://cdn.razorpay.com https://www.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://*.clarity.ms https://www.clarity.ms https://scripts.clarity.ms https://files.rcsb.org https://models.rcsb.org https://pubchem.ncbi.nlm.nih.gov https://genome.ucsc.edu http://localhost:8001 http://127.0.0.1:8001; frame-src 'self' blob: https://checkout.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.youtube.com https://www.youtube-nocookie.com; media-src 'self' https: data: blob:; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self' https://formspree.io; manifest-src 'self'; frame-ancestors 'none'"
    ),
    "blog": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://checkout.razorpay.com https://cdn.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.clarity.ms https://scripts.clarity.ms https://cdn.jsdelivr.net https://cdn.sheetjs.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com https://checkout.razorpay.com https://cdn.razorpay.com https://www.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://*.clarity.ms https://www.clarity.ms https://scripts.clarity.ms https://files.rcsb.org https://models.rcsb.org https://pubchem.ncbi.nlm.nih.gov https://genome.ucsc.edu http://localhost:8001 http://127.0.0.1:8001; frame-src 'self' blob: https://checkout.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.youtube.com https://www.youtube-nocookie.com; media-src 'self' https: data: blob:; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self' https://formspree.io; manifest-src 'self'; frame-ancestors 'none'"
    ),
    "default": (
        "default-src 'self'; script-src 'self' 'unsafe-inline' 'unsafe-eval' https://checkout.razorpay.com https://cdn.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.clarity.ms https://scripts.clarity.ms https://cdn.jsdelivr.net https://cdn.sheetjs.com; style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; font-src 'self' data: https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com https://checkout.razorpay.com https://cdn.razorpay.com https://www.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://*.clarity.ms https://www.clarity.ms https://scripts.clarity.ms https://files.rcsb.org https://models.rcsb.org https://pubchem.ncbi.nlm.nih.gov https://genome.ucsc.edu http://localhost:8001 http://127.0.0.1:8001; frame-src 'self' blob: https://checkout.razorpay.com https://api.razorpay.com https://www.googletagmanager.com https://www.youtube.com https://www.youtube-nocookie.com; media-src 'self' https: data: blob:; worker-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self' https://formspree.io; manifest-src 'self'; frame-ancestors 'none'"
    ),
}

# ---------------------------------------------------------------------------
# URI → policy matching (order matters: specific first, then catch-all)
# ---------------------------------------------------------------------------

URI_RULES = [
    # Exact path matches (clean URLs from Vercel rewrites)
    (re.compile(r"^/admin(?:-security(?:\.html)?)?$"), "admin"),
    (re.compile(r"^/primer(?:\.html)?$"),         "primer"),
    (re.compile(r"^/demo(?:\.html)?$"),           "demo"),
    (re.compile(r"^/docking(?:\.html)?$"),        "docking"),
    (re.compile(r"^/index\.html$"),               "index"),
    # Prefix match for blog
    (re.compile(r"^/blog(?:/.*)?$"),              "blog"),
    # /r/:code → primer (short-link redirect)
    (re.compile(r"^/r/"),                         "primer"),
]


def _get_csp(uri: str) -> str:
    """Return the CSP policy string for a given request URI."""
    for pattern, policy_key in URI_RULES:
        if pattern.match(uri):
            return CSP_POLICIES[policy_key]
    return CSP_POLICIES["default"]


# ---------------------------------------------------------------------------
# Lambda@Edge handler — ORIGIN RESPONSE trigger
# ---------------------------------------------------------------------------

def handler(event, context):
    """
    CloudFront ORIGIN RESPONSE event.

    event['request']  — the original viewer request
    event['response'] — the origin response (we modify headers on this)
    """
    request = event["request"]
    response = event["response"]

    uri = request["uri"]

    # Normalise: strip trailing slash (except root)
    if uri != "/" and uri.endswith("/"):
        uri = uri.rstrip("/")

    csp = _get_csp(uri)

    # Set header (case-insensitive merge; Lambda@Edge lowercases keys)
    response["headers"]["content-security-policy"] = {
        "key": "Content-Security-Policy",
        "value": csp,
    }
    # Defense-in-depth security headers alongside the edge viewer-response function.
    for hdr_key, hdr_val in (
        ("x-content-type-options", "nosniff"),
        ("x-frame-options", "DENY"),
        ("referrer-policy", "strict-origin-when-cross-origin"),
        ("permissions-policy", "camera=(), microphone=(), geolocation=(), browsing-topics=()"),
        ("strict-transport-security", "max-age=31536000; includeSubDomains; preload"),
    ):
        response["headers"][hdr_key] = {"key": hdr_key, "value": hdr_val}

    return response
