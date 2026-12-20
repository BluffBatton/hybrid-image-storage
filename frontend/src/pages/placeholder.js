import { element, icon, pageHeading } from '../ui.js';

export function mountPlaceholder(container, page) {
  const panel = element('section', 'placeholder-panel');
  const box = element('span', 'placeholder-icon');
  box.append(icon(page.icon));
  panel.append(box, element('h2', '', 'This route is unavailable'));
  const link = element('a', 'button secondary', 'Back to Overview');
  link.href = '#/overview';
  panel.append(link);
  container.replaceChildren(pageHeading(page.label), panel);
}
