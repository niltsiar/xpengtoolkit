# The Playwright image is used because it already carries Node and Chromium -
# guardian_token.mjs needs both - and a python3. cryptography is the login
# code's only third-party import, so the image stays close to the solver
# add-on's.
# Pinned by digest (the multi-arch list behind the tag on 2026-12-23), so a
# re-pushed tag cannot change what an HAOS host builds.
FROM mcr.microsoft.com/playwright:v1.66.1-jammy@sha256:5998689d6e9096a1dcf8340e960a35fe4369b933bc0746d0e1ec83348e084673

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-pip tini \
 && pip3 install --no-cache-dir cryptography==50.0.2 \
 && rm -rf /var/lib/apt/lists/*

# guardian_token.mjs runs NetEase's Guardian SDK in a real browser, so it needs
# the playwright-core client as well as Chromium. It resolves that module from
# <XPENG_PLAYWRIGHT_DIR>/node_modules, and the onboarding tool points
# XPENG_PLAYWRIGHT_DIR at the add-on's own directory, so declare the dependency
# and install it beside this add-on's code - the same thing the slider-solver
# add-on does. Without it the renewal clears the slider and then dies at
# "guardian failed: playwright-core not found".
#
# Keep this version equal to the base image tag above: the client library and
# the browser build have to match.
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund

COPY run.sh renew_server.py ./
COPY vendor/ ./vendor/
RUN chmod +x /app/run.sh

# The base image keeps its browser builds here. Being explicit means the add-on
# does not depend on that ENV surviving a base image change.
ENV PORT=8090 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD python3 -c "import urllib.request,os,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8090')+'/healthz',timeout=5).status==200 else 1)"

# Chromium leaves orphan processes behind; tini, as PID 1, reaps them.
CMD ["tini", "--", "/app/run.sh"]
