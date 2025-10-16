import http from 'k6/http';
import { check, sleep } from 'k6';

export const options = {
  scenarios: {
    shortener_flow: {
      executor: 'constant-vus',
      vus: 10,
      duration: '1m'
    },
  },
};

const BASE = 'api_base_url';

export default function () {
  const createPayload = JSON.stringify({ original_url: 'https://cloud.ru' });
  const params = { headers: { 'Content-Type': 'application/json' } };

  const createRes = http.post(`${BASE}/shorten`, createPayload, params);

  check(createRes, {
    'create - status 201/200': r => r.status === 201 || r.status === 200,
    'create - has short_code': r => !!r.json('short_code'),
  });

  const shortCode = createRes.json('short_code');
  const targetURL = `${BASE}/${shortCode}`;

  for (let i = 0; i < 20; i++) {
    const res = http.get(targetURL, { redirects: 0 });
    check(res, {
      'redirect status 302/301': r => r.status === 302 || r.status === 301,
    });
  }

  sleep(1);
}
