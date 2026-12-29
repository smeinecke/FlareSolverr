const HTML_HEADERS = {
  "content-type": "text/html; charset=utf-8",
  "cache-control": "no-store",
  "x-robots-tag": "noindex, nofollow"
};

const JSON_HEADERS = {
  "content-type": "application/json; charset=utf-8",
  "cache-control": "no-store",
  "x-robots-tag": "noindex, nofollow"
};

const FIXTURE_NAME = "flaresolverr-controlled-cloudflare-target";
const APP_COOKIE_NAME = "fixture_session";
const APP_COOKIE_VALUE = "flaresolverr-app-cookie";
const APP_COOKIE = `${APP_COOKIE_NAME}=${APP_COOKIE_VALUE}; Path=/; Max-Age=3600; HttpOnly; Secure; SameSite=Lax`;

const GET_BODY = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Cloudflare Solver Fixture</title>
</head>
<body>
  <main id="fixture-root">
    <h1>Cloudflare Solver Fixture</h1>
    <p id="fixture-marker">${FIXTURE_NAME}</p>
  </main>
</body>
</html>`;

const METHOD_NOT_ALLOWED_BODY = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>405 Not Allowed</title>
</head>
<body>
  <h1>405 Not Allowed</h1>
  <p>POST is intentionally rejected by this fixture.</p>
</body>
</html>`;

function methodNotAllowed(allow) {
  return new Response(METHOD_NOT_ALLOWED_BODY, {
    status: 405,
    headers: {
      ...HTML_HEADERS,
      "allow": allow
    }
  });
}

function jsonResponse(request, payload, extraHeaders = {}) {
  return new Response(request.method === "HEAD" ? null : `${JSON.stringify(payload, null, 2)}\n`, {
    status: 200,
    headers: {
      ...JSON_HEADERS,
      ...extraHeaders
    }
  });
}

export default {
  async fetch(request) {
    const url = new URL(request.url);

    if (url.pathname === "/echo") {
      if (!["GET", "HEAD", "POST"].includes(request.method)) {
        return methodNotAllowed("GET, HEAD, POST");
      }
      const body = request.method === "POST" ? await request.text() : null;
      const cookieHeader = request.headers.get("cookie") || "";
      return jsonResponse(request, {
        fixture: FIXTURE_NAME,
        method: request.method,
        path: url.pathname,
        search: url.search,
        contentType: request.headers.get("content-type"),
        body,
        bodyLength: body === null ? 0 : body.length,
        cookies: {
          cfClearance: cookieHeader.includes("cf_clearance="),
          fixtureSession: cookieHeader.includes(`${APP_COOKIE_NAME}=`)
        },
        headers: {
          xFlaresolverrFixture: request.headers.get("x-flaresolverr-fixture")
        }
      });
    }

    if (url.pathname === "/cookie") {
      if (!["GET", "HEAD"].includes(request.method)) {
        return methodNotAllowed("GET, HEAD");
      }
      return jsonResponse(
        request,
        {
          fixture: FIXTURE_NAME,
          method: request.method,
          path: url.pathname,
          cookie: {
            name: APP_COOKIE_NAME,
            value: APP_COOKIE_VALUE,
            httpOnly: true,
            secure: true,
            sameSite: "Lax"
          }
        },
        { "set-cookie": APP_COOKIE }
      );
    }

    if (url.pathname !== "/") {
      return new Response("Not Found", {
        status: 404,
        headers: {
          "content-type": "text/plain; charset=utf-8",
          "cache-control": "no-store",
          "x-robots-tag": "noindex, nofollow"
        }
      });
    }

    if (request.method === "GET" || request.method === "HEAD") {
      return new Response(request.method === "HEAD" ? null : GET_BODY, {
        status: 200,
        headers: HTML_HEADERS
      });
    }
    if (request.method === "POST") {
      return methodNotAllowed("GET, HEAD");
    }
    return methodNotAllowed("GET, HEAD, POST");
  }
};
