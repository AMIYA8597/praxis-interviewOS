/** @type {import('next').NextConfig} */
const nextConfig = {
  distDir: process.env.VERCEL ? '../../.next' : '.next',

  async rewrites() {
    // The browser API client calls same-origin `/api/v1/...`; these rewrites forward it to the
    // backend. Each rule is independent: requiring both URLs meant a missing realtime URL
    // silently disabled the API proxy too, so every browser API call 404'd.
    const apiBase = (process.env.NEXT_PUBLIC_API_BASE_URL || '').replace(/\/+$/, '');
    const realtimeBase = (process.env.NEXT_PUBLIC_REALTIME_URL || '').replace(/\/+$/, '');
    const rules = [];
    if (apiBase) {
      rules.push({ source: '/api/v1/:path*', destination: `${apiBase}/api/v1/:path*` });
    }
    if (realtimeBase) {
      rules.push({ source: '/realtime/:path*', destination: `${realtimeBase}/:path*` });
    }
    return rules;
  },

  async headers() {
    const apiBase = process.env.NEXT_PUBLIC_API_BASE_URL ?? '';
    const realtimeBase = process.env.NEXT_PUBLIC_REALTIME_URL ?? '';
    const apiOrigin = apiBase.replace(/\/+$/, '');
    const realtimeOrigin = realtimeBase.replace(/\/+$/, '');
    const connectSrc = [
      "'self'",
      'https://*.supabase.co',
      apiOrigin,
      realtimeOrigin,
    ].filter(Boolean).join(' ');

    return [
      {
        source: '/(.*)',
        headers: [
          { key: 'X-Frame-Options', value: 'DENY' },
          { key: 'X-Content-Type-Options', value: 'nosniff' },
          { key: 'Referrer-Policy', value: 'strict-origin-when-cross-origin' },
          { key: 'Permissions-Policy', value: 'camera=(), microphone=(self), geolocation=()' },
          {
            key: 'Content-Security-Policy',
            value: `default-src 'self'; connect-src ${connectSrc}; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:;`,
          },
        ],
      },
    ];
  },
};

module.exports = nextConfig;
