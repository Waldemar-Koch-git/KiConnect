// Must load before MathJax so its configuration is available at startup.
window.MathJax = {
  loader: { load: ['ui/safe'] },
  tex: { inlineMath: [['$', '$'], ['\\(', '\\)']], displayMath: [['$$', '$$'], ['\\[', '\\]']], processEscapes: true },
  // Expose MathML for accessible output and Word equation paste.
  options: {
    skipHtmlTags: ['script', 'noscript', 'style', 'textarea', 'pre', 'code'],
    // Project messages ignore arbitrary text, but include the formula wrappers
    // created by formatText(). Use the bundled Safe extension for TeX attributes.
    processHtmlClass: 'math-inline|math-block',
    safeOptions: { allow: { URLs: 'none', styles: 'none', cssIDs: 'none', classes: 'none' } },
    menuOptions: { settings: { assistiveMml: true } },
    enableMenu: true,
  },
  chtml: {
    fontURL: new URL('_render/newcm-font/chtml/woff2', document.baseURI).href,
    dynamicPrefix: new URL('_render/newcm-font/chtml/dynamic', document.baseURI).href,
  },
  startup: { typeset: false },
};
