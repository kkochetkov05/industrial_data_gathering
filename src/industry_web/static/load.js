const form = document.querySelector('#source-load');
const message = document.querySelector('#load-message');
const state = JSON.parse(document.querySelector('#load-state').textContent);
const labels = new Map(Array.from(form.querySelectorAll('[data-source]'), row => [row.dataset.source, row.dataset.label]));
const names = {install: 'Установка', import: 'Импорт'};
const states = {pending: 'В очереди', running: 'Выполняется', completed: 'Готово', failed: 'Ошибка',
  partial: 'Завершено с ошибками', interrupted: 'Прервано'};

function showMessage(text) {
  message.textContent = text;
  message.hidden = !text;
}

function controls(locked) {
  for (const control of form.querySelectorAll('button, input')) control.disabled = locked;
}

function progressCount(item) {
  if (item.processed == null || !item.unit) return null;
  if (item.unit === 'bytes') return (item.processed / 1048576).toFixed(1) + ' МиБ';
  const unit = {files: 'файлов', pages: 'страниц', rows: 'строк'}[item.unit];
  return item.processed + (item.total == null ? '' : ' / ' + item.total) + ' ' + unit;
}

function showBatch(batch) {
  if (!batch) return;
  document.querySelector('#batch-status').hidden = false;
  document.querySelector('#batch-progress').textContent = names[batch.action] + ' · ' + states[batch.state];
  const rows = batch.items.map(item => {
    const row = document.createElement('li');
    const status = batch.state === 'interrupted' && ['running', 'pending'].includes(item.state) ? 'interrupted' : item.state;
    const details = item.error || (item.count != null ? item.count + ' записей' :
      [item.phase, progressCount(item)].filter(value => value != null).join(' · '));
    row.textContent = labels.get(item.source) + ' · ' + states[status] + (details ? ' · ' + details : '');
    if (item.run) {
      const link = document.createElement('a');
      link.textContent = status === 'completed' ? 'Результат' : 'Журнал';
      link.href = status === 'completed' ? '/?run=' + item.run : '/api/runs/' + item.run + '/log';
      row.append(' · ', link);
    }
    return row;
  });
  document.querySelector('#batch-items').replaceChildren(...rows);
}

async function watch() {
  try {
    const response = await fetch('/api/load-batches');
    if (!response.ok) throw Error('Не удалось прочитать состояние операции.');
    const {batch, active} = await response.json();
    showBatch(batch);
    if (batch?.state === 'running' || active) {
      setTimeout(watch, 700);
    } else {
      location.reload();
    }
  } catch (error) {
    showMessage(error.message);
    setTimeout(watch, 1800);
  }
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  const action = event.submitter?.value;
  const sources = new FormData(form).getAll(action);
  if (!sources.length) {
    showMessage('Отметьте источники в нужном столбце.');
    return;
  }
  controls(true);
  showMessage('Запускаем операцию…');
  try {
    const response = await fetch('/api/load-batches', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Import-Token': form.dataset.token},
      body: JSON.stringify({action, sources}),
    });
    const data = await response.json();
    if (!response.ok && response.status !== 409) throw Error(data.error);
    showMessage(response.status === 409 ? data.error : '');
    watch();
  } catch (error) {
    controls(false);
    showMessage(error.message);
  }
});

showBatch(state.batch);
if (state.batch?.state === 'running' || state.active) watch();
