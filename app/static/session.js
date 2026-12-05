(() => {
  const token = new URLSearchParams(location.hash.slice(1)).get('token') || '';
  history.replaceState(null, '', location.pathname);
  if ((/^[A-Za-z0-9_-]{43}$/.test(token) || /^[crv]1\.[A-Za-z0-9_.-]{1,500}$/.test(token))) {
    if (token.startsWith('v1.')) document.body.classList.add('vip-entry');
    document.getElementById('token').value = token;
    document.getElementById('continue').disabled = false;
  } else {
    document.getElementById('missing').hidden = false;
  }
})();
