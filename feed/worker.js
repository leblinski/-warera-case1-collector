// Serves the collector's feed to the suite, and to nothing else: this Worker has no public
// address (see wrangler.toml), so a request can only arrive over the suite's binding.
export default {
  fetch(req, env) {
    if (req.method !== 'GET' && req.method !== 'HEAD') return new Response(null, { status: 405 });
    return env.ASSETS.fetch(req);
  },
};
