/* Allow-listed info-hub article renderer: no management functionality. */
    const articleTags = new Set(
      "a abbr address article b blockquote br caption cite code col colgroup dd del details div dl dt em figcaption figure font h1 h2 h3 h4 h5 h6 hr i img ins kbd li mark ol p pre q s samp section small span strong sub summary sup table tbody td tfoot th thead time tr u ul var wbr".split(" ")
    );
    const mathTags = new Set("math mrow mi mn mo mfrac msup msub msubsup mroot msqrt mtable mtr mtd munder mover munderover mpadded mspace mtext semantics".split(" "));
    const mathNS = "http://www.w3.org/1998/Math/MathML";
    const htmlNS = "http://www.w3.org/1999/xhtml";
    const safeArticleID = /^[a-zA-Z0-9_\p{Script=Han}][a-zA-Z0-9_.:\p{Script=Han}-]{0,159}$/u;
    const safeDimension = /^(?:\d{1,4}(?:\.\d{1,2})?)(?:%|px|em|rem)?$/i;
    const safeColor = /^(?:#[0-9a-f]{3,8}|[a-z]{2,22}|rgba?\(\s*[\d.,% ]{1,38}\s*\))$/i;
    function articleURL(raw, sourceURL, image = false) {
      if (!raw || /[\x00-\x20]/.test(raw)) return null;
      try {
        const url = sourceURL ? new URL(raw, sourceURL) : new URL(raw);
        if (url.username || url.password) return null;
        if (image) return url.protocol === "https:" && !url.port &&
          (url.hostname === "csdnimg.cn" || url.hostname.endsWith(".csdnimg.cn")) ? url.href : null;
        return ["http:","https:"].includes(url.protocol) ? url.href : null;
      } catch { return null; }
    }
    function articleFragment(html, sourceURL) {
      const inert = document.createElement("template");
      inert.innerHTML = html;
      const result = document.createDocumentFragment();
      function copy(node, parent, depth) {
        if (depth > 100) return;
        if (node.nodeType === Node.TEXT_NODE) {
          parent.append(document.createTextNode(node.data));
          return;
        }
        if (node.nodeType !== Node.ELEMENT_NODE) return;
        const tag = node.localName;
        if (node.namespaceURI === mathNS && mathTags.has(tag)) {
          const math = document.createElementNS(mathNS,tag);
          if (tag === "math" && node.getAttribute("display") === "block") math.setAttribute("display","block");
          for (const child of node.childNodes) copy(child,math,depth+1);
          parent.append(math);
          return;
        }
        if (node.namespaceURI !== htmlNS || !articleTags.has(tag)) return;
        const child = document.createElement(tag === "font" ? "span" : tag);
        const id = node.getAttribute("id");
        if (id && safeArticleID.test(id)) child.id = "article-ref-" + id;
        const classes = [...node.classList].filter(name => /^(?:hljs(?:-[\w-]+)?|lang(?:uage)?-[\w-]+|token|keyword|string|comment|katex(?:-[\w-]+)?)$/.test(name));
        if (classes.length) child.className = classes.join(" ");
        const title = node.getAttribute("title");
        if (title) child.title = title.slice(0,500);
        const align = node.getAttribute("align") || node.style.textAlign;
        if (/^(?:left|right|center|justify)$/.test(align || "")) child.style.textAlign = align;
        if (tag === "a") {
          const href = node.getAttribute("href");
          if (href?.startsWith("#") && safeArticleID.test(href.slice(1))) {
            child.href = "#article-ref-" + href.slice(1);
          } else {
            const url = articleURL(href,sourceURL);
            if (url) {
              child.href = url;
              child.target = "_blank";
              child.rel = "noopener noreferrer";
            }
          }
        } else if (tag === "img") {
          const url = articleURL(node.getAttribute("src"),sourceURL,true);
          const alt = node.getAttribute("alt") || "";
          if (!url) {
            if (alt) parent.append(document.createTextNode(alt));
            return;
          }
          child.src = url;
          child.alt = alt;
          child.loading = "lazy";
          child.decoding = "async";
          child.referrerPolicy = "no-referrer";
          const width = node.getAttribute("width");
          const height = node.getAttribute("height");
          if (width && safeDimension.test(width)) child.style.width = /^\d+$/.test(width) ? width+"px" : width;
          if (height && /^\d{1,4}$/.test(height) && width && /^\d{1,4}$/.test(width) && Number(width) && Number(height)) {
            child.style.aspectRatio = width + " / " + height;
          }
        }
        if (tag === "font") {
          const color = node.getAttribute("color");
          const size = node.getAttribute("size");
          const face = node.getAttribute("face");
          if (color && safeColor.test(color)) child.style.color = color;
          const sizes = ["","0.66em","0.82em","1em","1.15em","1.42em","1.7em","2.1em"];
          if (size && /^[1-7]$/.test(size)) child.style.fontSize = sizes[Number(size)];
          if (face && /^[\p{L}\p{N} ,'"_-]{1,90}$/u.test(face)) child.style.fontFamily = face;
        }
        if (["th","td"].includes(tag)) {
          for (const attr of ["colspan","rowspan"]) {
            const n = node.getAttribute(attr);
            if (n && /^\d{1,2}$/.test(n) && Number(n) > 0) child.setAttribute(attr,n);
          }
          const scope = node.getAttribute("scope");
          if (/^(?:col|row|colgroup|rowgroup)$/.test(scope || "")) child.setAttribute("scope",scope);
        }
        if (tag === "ol" || tag === "li") {
          const attr = tag === "ol" ? "start" : "value";
          const n = node.getAttribute(attr);
          if (n && /^-?\d{1,5}$/.test(n)) child.setAttribute(attr,n);
        }
        if (tag === "details" && node.hasAttribute("open")) child.open = true;
        for (const nested of node.childNodes) copy(nested,child,depth+1);
        if (tag === "table") {
          const wrapper = make("div","article-table-wrap");
          wrapper.append(child);
          parent.append(wrapper);
        } else parent.append(child);
      }
      for (const node of inert.content.childNodes) copy(node,result,0);
      return result;
    }
