const filterMenus = document.querySelectorAll('.filter-options');
for (const menu of filterMenus) {
  const panel = menu.querySelector('.filter-menu');
  menu.addEventListener('toggle', () => {
    if (!menu.open) return;
    for (const other of filterMenus) {
      if (other !== menu) other.open = false;
    }
    panel.style.removeProperty('--menu-shift');
    const rightEdge = document.documentElement.clientWidth - 16;
    const overflow = panel.getBoundingClientRect().right - rightEdge;
    if (overflow > 0) panel.style.setProperty('--menu-shift', `-${overflow}px`);
  });
  menu.addEventListener('change', () => {
    const count = menu.querySelectorAll('input:checked').length;
    menu.querySelector('.filter-count').textContent = count ? ` · ${count}` : '';
  });
  menu.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !menu.open) return;
    event.preventDefault();
    menu.open = false;
    menu.querySelector('summary').focus();
  });
}

document.addEventListener('click', event => {
  for (const menu of filterMenus) {
    if (!menu.contains(event.target)) menu.open = false;
  }
  if (event.target.closest('a, button') || window.getSelection()?.toString()) return;
  event.target.closest('#overview-records tbody tr')?.querySelector('a')?.click();
});

window.addEventListener('resize', () => {
  for (const menu of filterMenus) menu.open = false;
});
