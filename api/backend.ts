export const config = {
  maxDuration: 15,
};

const DEFAULT_BACKEND_ORIGIN = 'https://readinstead.onrender.com';

function resolveBackendOrigin(): string {
  const raw = (process.env.BACKEND_URL || process.env.VITE_BACKEND_URL || DEFAULT_BACKEND_ORIGIN).trim().replace(/\/+$/, '');
  if (!raw || raw.includes('localhost') || raw.includes('127.0.0.1')) {
    return DEFAULT_BACKEND_ORIGIN;
  }
  return raw;
}

function sanitizeTargetPath(rawPath: string | null): string | null {
  if (!rawPath) return null;
  const trimmed = rawPath.trim();
  if (!trimmed.startsWith('/') || trimmed.startsWith('//') || trimmed.includes('://')) {
    return null;
  }
  if (trimmed === '/health' || trimmed.startsWith('/health?') || trimmed.startsWith('/health/') || trimmed.startsWith('/api/')) {
    return trimmed;
  }
  return null;
}

async function handleWebRequest(request: Request): Promise<Response> {
  const url = new URL(request.url);
  const targetPath = sanitizeTargetPath(url.searchParams.get('path'));
  if (!targetPath) {
    return new Response(JSON.stringify({ error: 'Invalid or missing target backend path.' }), {
      status: 400,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  const upstreamUrl = `${resolveBackendOrigin()}${targetPath}`;
  const forwardHeaders: Record<string, string> = {};
  const auth = request.headers.get('authorization');
  const contentType = request.headers.get('content-type');
  const accept = request.headers.get('accept');
  if (auth) forwardHeaders['Authorization'] = auth;
  if (contentType) forwardHeaders['Content-Type'] = contentType;
  if (accept) forwardHeaders['Accept'] = accept;

  const hasBody = request.method !== 'GET' && request.method !== 'HEAD';
  const bodyBuf = hasBody ? await request.arrayBuffer() : undefined;

  try {
    const upstreamRes = await fetch(upstreamUrl, {
      method: request.method,
      headers: forwardHeaders,
      body: bodyBuf && bodyBuf.byteLength > 0 ? bodyBuf : undefined,
    });

    const respHeaders = new Headers();
    const resCt = upstreamRes.headers.get('content-type');
    if (resCt) respHeaders.set('Content-Type', resCt);
    respHeaders.set('Cache-Control', 'no-store, max-age=0');

    return new Response(upstreamRes.body, {
      status: upstreamRes.status,
      headers: respHeaders,
    });
  } catch (err: any) {
    return new Response(
      JSON.stringify({
        error: 'Upstream Render backend request failed.',
        detail: err?.message || 'Connection failed',
      }),
      {
        status: 502,
        headers: { 'Content-Type': 'application/json' },
      }
    );
  }
}

export async function GET(request: Request) {
  return handleWebRequest(request);
}

export async function POST(request: Request) {
  return handleWebRequest(request);
}

export async function DELETE(request: Request) {
  return handleWebRequest(request);
}

export async function PUT(request: Request) {
  return handleWebRequest(request);
}

export default async function handler(req: any, res: any) {
  if (req && res && typeof res.status === 'function') {
    const proto = req.headers?.['x-forwarded-proto'] || 'https';
    const host = req.headers?.host || 'localhost';
    const fullUrl = `${proto}://${host}${req.url || ''}`;
    const urlObj = new URL(fullUrl);
    const targetPath = sanitizeTargetPath(urlObj.searchParams.get('path'));

    if (!targetPath) {
      return res.status(400).json({ error: 'Invalid or missing target backend path.' });
    }

    const upstreamUrl = `${resolveBackendOrigin()}${targetPath}`;
    const forwardHeaders: Record<string, string> = {};
    if (req.headers?.authorization) forwardHeaders['Authorization'] = req.headers.authorization;
    if (req.headers?.['content-type']) forwardHeaders['Content-Type'] = req.headers['content-type'];
    if (req.headers?.accept) forwardHeaders['Accept'] = req.headers.accept;

    let bodyPayload: any = undefined;
    if (req.method !== 'GET' && req.method !== 'HEAD') {
      if (Buffer.isBuffer(req.body) || typeof req.body === 'string') {
        bodyPayload = req.body;
      } else if (req.body && typeof req.body === 'object') {
        bodyPayload = JSON.stringify(req.body);
        if (!forwardHeaders['Content-Type']) {
          forwardHeaders['Content-Type'] = 'application/json';
        }
      }
    }

    try {
      const upstreamRes = await fetch(upstreamUrl, {
        method: req.method || 'GET',
        headers: forwardHeaders,
        body: bodyPayload,
      });

      const ct = upstreamRes.headers.get('content-type') || 'application/json';
      res.setHeader('Content-Type', ct);
      res.setHeader('Cache-Control', 'no-store, max-age=0');
      const buf = Buffer.from(await upstreamRes.arrayBuffer());
      return res.status(upstreamRes.status).send(buf);
    } catch (err: any) {
      return res.status(502).json({
        error: 'Upstream Render backend request failed.',
        detail: err?.message || 'Connection failed',
      });
    }
  }

  return handleWebRequest(req);
}
