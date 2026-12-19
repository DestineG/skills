// Looks up draw.io shape styles for icons, so the skill never guesses mxgraph.*
// names. Searches the stencil index behind the draw.io MCP servers' search_shapes
// tool (every built-in shape library), then the draw.io icon service for logos
// and icons the libraries lack. Needs Node.js 18+ (fetch) and network access.
//
// Usage: node find-shapes.js "aws4 lambda" "github" "slack"
//
// Prints a "# query" block per argument with one "title widthxheight style" line
// per match. A shape matches when every word of the query is one of its tags; the
// first tag is its library (aws4, azure2, gcp2, cisco19, kubernetes, ...).

var INDEX_URL = "https://cdn.jsdelivr.net/gh/jgraph/drawio-mcp@main/shape-search/search-index.json";
var ICON_SEARCH_URL = "https://icons.diagrams.net/api/icons/search?p=0&c=3&q=";

// ICON_STYLE_PREFIX in shared/icon-search.js
var ICON_STYLE_PREFIX = "shape=image;html=1;verticalAlign=top;" +
  "verticalLabelPosition=bottom;labelBackgroundColor=default;imageAspect=0;" +
  "aspect=fixed;image=";

var LIMIT = 6;

function configureProxy(env, http)
{
  var proxy = env.https_proxy || env.HTTPS_PROXY || env.http_proxy || env.HTTP_PROXY;
  if (!proxy) return;
  if (typeof http.setGlobalProxyFromEnv !== "function")
  {
    throw new Error("Proxy detected. Use Node.js 24.14+ or a runtime with http.setGlobalProxyFromEnv for built-in proxy support.");
  }
  try
  {
    http.setGlobalProxyFromEnv({ HTTPS_PROXY: proxy, NO_PROXY: env.no_proxy || env.NO_PROXY });
  }
  catch
  {
    throw new Error("Invalid proxy configuration. Check HTTPS_PROXY and HTTP_PROXY.");
  }
}

async function loadJson(url, timeout)
{
  var response = await fetch(url, { signal: AbortSignal.timeout(timeout) });
  if (!response.ok) throw new Error("HTTP " + response.status);
  return response.json();
}

function networkError(service, error)
{
  var reason = error.cause && error.cause.code || error.message;
  console.error("Could not load " + service + " (" + reason +
    "). Check connectivity and HTTPS_PROXY, HTTP_PROXY or NO_PROXY.");
}

// Library images such as image=img/lib/azure2/... resolve only inside the draw.io
// editor (an SVG export points them at the local app), so make them absolute, as
// toAbsoluteImageUrl in shared/shape-search.js does for the MCP servers.
function toAbsoluteImageUrl(style)
{
  return style.replace(/(^|;)image=(?!https?:|data:)\/?/g, "$1image=https://app.diagrams.net/");
}

function words(text)
{
  return text.toLowerCase().split(/\W+/).filter(function(word)
  {
    return word.length > 0;
  });
}

async function searchIcons(query)
{
  try
  {
    var data = await loadJson(ICON_SEARCH_URL + encodeURIComponent(query), 10000);

    return data.images.filter(function(img)
    {
      return /^https:\/\/[^;&"'<>\s]+$/.test(img.url);
    }).map(function(img)
    {
      return img.title + " 48x48 " + ICON_STYLE_PREFIX + img.url;
    });
  }
  catch (e)
  {
    networkError("icons from icons.diagrams.net", e);
    return null;
  }
}

async function main()
{
  var queries = process.argv.slice(2);

  if (queries.length === 0)
  {
    console.error("Usage: node find-shapes.js \"aws4 lambda\" \"github\" ...");
    process.exit(2);
  }

  if (typeof fetch !== "function")
  {
    console.error("find-shapes.js needs Node.js 18 or later.");
    process.exit(1);
  }

  configureProxy(process.env, require("node:http"));
  var index;

  try
  {
    index = await loadJson(INDEX_URL, 30000);
    if (!Array.isArray(index)) throw new Error("Unexpected index format");
  }
  catch (e)
  {
    networkError("the shape index from " + INDEX_URL, e);
    process.exit(1);
  }

  for (var i = 0; i < queries.length; i++)
  {
    var terms = words(queries[i]);
    var lines = index.filter(function(shape)
    {
      var tags = words(shape.tags || "");

      return terms.length > 0 && terms.every(function(term)
      {
        return tags.indexOf(term) >= 0;
      });
    }).slice(0, LIMIT).map(function(shape)
    {
      return shape.title + " " + shape.w + "x" + shape.h + " " + toAbsoluteImageUrl(shape.style);
    });

    if (lines.length < LIMIT)
    {
      var icons = await searchIcons(queries[i]);
      if (icons === null && !lines.length)
      {
        console.log("# " + queries[i] + "\n(icon search unavailable)");
        process.exitCode = 1;
        continue;
      }
      lines = lines.concat(icons || []);
    }

    console.log("# " + queries[i] + "\n" + (lines.length > 0 ? lines.join("\n") : "(no match)"));
  }
}

if (require.main === module)
{
  main().catch(function(error)
  {
    console.error(error.message);
    process.exitCode = 1;
  });
}
else
{
  module.exports = { configureProxy: configureProxy };
}
