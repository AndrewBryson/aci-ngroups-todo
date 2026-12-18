const errorBox = document.querySelector('#error');
async function request(path, method = 'GET', body) {
  const response = await fetch(path, {
    method,
    headers: method === 'GET' ? {} : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body)
  });
  if (!response.ok) throw new Error((await response.json()).error || `HTTP ${response.status}`);
  document.querySelector('#status').textContent = `Served by container: ${response.headers.get('x-instance-id')}`;
  return response.status === 204 ? null : response.json();
}
async function action(work) {
  errorBox.textContent = '';
  try { await work(); } catch (error) { errorBox.textContent = error.message; }
}
async function refresh() {
  const todos = await request('/api/todos');
  const list = document.querySelector('#todos');
  list.replaceChildren();
  for (const todo of todos) {
    const item = document.createElement('li');
    const check = document.createElement('input');
    check.type = 'checkbox';
    check.checked = todo.completed;
    check.setAttribute('aria-label', `Complete ${todo.title}`);
    check.addEventListener('change', () => action(async () => {
      await request(`/api/todos/${todo.id}`, 'PUT', { title: todo.title, completed: check.checked });
      await refresh();
    }));
    const title = document.createElement('span');
    title.textContent = todo.title;
    if (todo.completed) title.className = 'completed';
    const remove = document.createElement('button');
    remove.textContent = 'Delete';
    remove.className = 'secondary';
    remove.addEventListener('click', () => action(async () => {
      await request(`/api/todos/${todo.id}`, 'DELETE', {});
      await refresh();
    }));
    item.append(check, title, remove);
    list.append(item);
  }
}
document.querySelector('#create').addEventListener('submit', event => {
  event.preventDefault();
  action(async () => {
    const input = document.querySelector('#title');
    await request('/api/todos', 'POST', { title: input.value, completed: false });
    input.value = '';
    await refresh();
  });
});
document.querySelector('#refresh').addEventListener('click', () => action(refresh));
action(refresh);
