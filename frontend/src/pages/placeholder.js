import { element, icon, pageHeading } from '../ui.js';

export function mountPlaceholder(container, page) {
  const heading = pageHeading(page.label, page.imageId ? `Image ID ${page.imageId}` : undefined);
  if (page.imageId) heading.querySelector('p').classList.add('mono');
  const panel = element('section', 'placeholder-panel');
  const box = element('span', 'placeholder-icon');
  box.append(icon(page.icon));
  const title = element('h2', '', page.missing ? 'This route is unavailable' : 'Coming in a later stage');
  panel.append(box, title);
  if (page.detail) panel.append(element('p', '', page.detail));
  const link = element('a', 'button secondary', page.imageId ? 'Back to Image Library' : 'Back to Overview');
  link.href = page.imageId ? '#/library' : '#/overview';
  panel.append(link);
  container.replaceChildren(heading, panel);
}
