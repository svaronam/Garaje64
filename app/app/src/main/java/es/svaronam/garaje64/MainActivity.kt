package es.svaronam.garaje64

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlertDialog
import android.content.ActivityNotFoundException
import android.content.ContentValues
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import android.util.Base64
import android.view.ViewGroup
import android.webkit.*
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import java.io.File

private const val MAX_FOTOS = 12

class MainActivity : ComponentActivity() {

    private lateinit var web: WebView
    private var callbackFotos: ValueCallback<Array<Uri>>? = null
    private var uriCamara: Uri? = null
    private var fichCamara: File? = null
    private var varias = false                    // el <input> admite varias fotos
    private val rafaga = mutableListOf<Uri>()     // fotos hechas seguidas con la cámara
    private val prefs by lazy { getSharedPreferences("garaje64", MODE_PRIVATE) }

    private val selectorFoto = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { res ->
        val cb = callbackFotos ?: return@registerForActivityResult
        // galería: una o varias
        val elegidas = mutableListOf<Uri>()
        if (res.resultCode == RESULT_OK) {
            res.data?.clipData?.let { c -> for (i in 0 until c.itemCount) elegidas += c.getItemAt(i).uri }
            if (elegidas.isEmpty()) res.data?.data?.let { elegidas += it }
        }
        // cámara: si ha hecho la foto, en modo varias se vuelve a abrir para la siguiente
        val hecha = res.resultCode == RESULT_OK && elegidas.isEmpty() && (fichCamara?.length() ?: 0L) > 0L
        if (hecha) {
            rafaga += uriCamara!!
            if (varias && rafaga.size < MAX_FOTOS) {
                if (rafaga.size == 1) Toast.makeText(this, "Haz la siguiente foto o pulsa atrás para terminar", Toast.LENGTH_LONG).show()
                lanzarCamara()
                return@registerForActivityResult
            }
        }
        val total = (rafaga + elegidas).take(MAX_FOTOS)
        rafaga.clear()
        callbackFotos = null
        cb.onReceiveValue(if (total.isEmpty()) null else total.toTypedArray())
    }

    private fun intentCamara(): Intent {
        val f = File(cacheDir, "foto_${System.currentTimeMillis()}.jpg")
        fichCamara = f
        uriCamara = FileProvider.getUriForFile(this, "$packageName.archivos", f)
        return Intent(MediaStore.ACTION_IMAGE_CAPTURE).putExtra(MediaStore.EXTRA_OUTPUT, uriCamara)
            .addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
    }

    private fun lanzarCamara() {
        try { selectorFoto.launch(intentCamara()) } catch (e: Exception) {
            val total = rafaga.toList(); rafaga.clear()
            callbackFotos?.onReceiveValue(if (total.isEmpty()) null else total.toTypedArray()); callbackFotos = null
        }
    }

    private val permisoCamara = registerForActivityResult(ActivityResultContracts.RequestPermission()) {
        abrirSelector()
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        web = WebView(this).apply {
            layoutParams = FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
            setBackgroundColor(0xFF14161A.toInt())
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.allowFileAccess = false
            settings.mediaPlaybackRequiresUserGesture = true
            addJavascriptInterface(Puente(), "Android")
            webViewClient = object : WebViewClient() {
                override fun onReceivedError(v: WebView, req: WebResourceRequest, err: WebResourceError) {
                    if (req.isForMainFrame) mostrarError(err.description?.toString() ?: "sin conexión")
                }
            }
            webChromeClient = object : WebChromeClient() {
                override fun onShowFileChooser(v: WebView, cb: ValueCallback<Array<Uri>>, p: FileChooserParams): Boolean {
                    callbackFotos?.onReceiveValue(null)
                    callbackFotos = cb
                    varias = p.mode == FileChooserParams.MODE_OPEN_MULTIPLE
                    rafaga.clear()
                    if (ContextCompat.checkSelfPermission(this@MainActivity, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
                        permisoCamara.launch(Manifest.permission.CAMERA)
                    } else abrirSelector()
                    return true
                }
            }
            setOnLongClickListener { false }
        }
        setContentView(web)

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                // primero cierra el panel abierto en la web; si no hay ninguno, sale
                web.evaluateJavascript(
                    "(function(){var m=document.querySelector('.modal.on');if(m){m.classList.remove('on');return 1}return 0})()"
                ) { r -> if (r != "1") finish() }
            }
        })

        val url = prefs.getString("url", null)
        if (url.isNullOrBlank()) pedirServidor() else web.loadUrl(url)
    }

    private fun abrirSelector() {
        val intents = mutableListOf<Intent>()
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
            intents += intentCamara()
        } else { uriCamara = null; fichCamara = null }
        val galeria = Intent(Intent.ACTION_GET_CONTENT).setType("image/*").addCategory(Intent.CATEGORY_OPENABLE)
            .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, varias)  // en la galería se pueden marcar varias
        val titulo = if (varias) "Fotos del coche (varias)" else "Foto del coche"
        val chooser = Intent.createChooser(galeria, titulo).putExtra(Intent.EXTRA_INITIAL_INTENTS, intents.toTypedArray())
        try { selectorFoto.launch(chooser) } catch (e: Exception) { callbackFotos?.onReceiveValue(null); callbackFotos = null }
    }

    private fun pedirServidor(error: String? = null) {
        val campo = EditText(this).apply {
            setText(prefs.getString("url", "http://homelab2:8796"))
            setSingleLine()
        }
        AlertDialog.Builder(this)
            .setTitle("Servidor Garaje64")
            .setMessage((error?.let { "No se pudo conectar: $it\n\n" } ?: "") +
                "Dirección del servidor (IP de la Pi en casa o de Tailscale):")
            .setView(campo)
            .setCancelable(false)
            .setPositiveButton("Conectar") { _, _ ->
                var u = campo.text.toString().trim()
                if (!u.startsWith("http")) u = "http://$u"
                prefs.edit().putString("url", u).apply()
                web.loadUrl(u)
            }
            .setNeutralButton("Reintentar") { _, _ -> web.loadUrl(prefs.getString("url", "")!!) }
            .show()
    }

    private fun mostrarError(msg: String) {
        web.loadData("<html><body style='background:#14161a'></body></html>", "text/html", "utf-8")
        pedirServidor(msg)
    }

    /** Funciones que la web puede llamar como window.Android.xxx() */
    inner class Puente {
        @JavascriptInterface
        fun shareText(texto: String) = runOnUiThread {
            startActivity(Intent.createChooser(
                Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, texto), "Compartir"))
        }

        @JavascriptInterface
        fun shareImage(dataUrl: String) {
            try {
                val bytes = Base64.decode(dataUrl.substringAfter(","), Base64.DEFAULT)
                val f = File(cacheDir, "wishlist.png").apply { writeBytes(bytes) }
                val uri = FileProvider.getUriForFile(this@MainActivity, "$packageName.archivos", f)
                runOnUiThread {
                    startActivity(Intent.createChooser(
                        Intent(Intent.ACTION_SEND).setType("image/png").putExtra(Intent.EXTRA_STREAM, uri)
                            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION), "Compartir wishlist"))
                }
            } catch (e: Exception) {
                runOnUiThread { Toast.makeText(this@MainActivity, "No se pudo compartir", Toast.LENGTH_SHORT).show() }
            }
        }

        @JavascriptInterface
        fun cambiarServidor() = runOnUiThread { pedirServidor() }

        /** Guarda un archivo (Excel, copia JSON) en Descargas/Garaje64 y ofrece abrirlo. */
        @JavascriptInterface
        fun guardarArchivo(nombre: String, mime: String, base64: String) {
            try {
                val bytes = Base64.decode(base64, Base64.DEFAULT)
                val uri: Uri
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    val valores = ContentValues().apply {
                        put(MediaStore.MediaColumns.DISPLAY_NAME, nombre)
                        put(MediaStore.MediaColumns.MIME_TYPE, mime)
                        put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/Garaje64")
                    }
                    uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, valores)
                        ?: throw IllegalStateException("No se pudo crear el archivo")
                    contentResolver.openOutputStream(uri)!!.use { it.write(bytes) }
                } else {
                    // Android 8-9: sin MediaStore.Downloads; se comparte desde la caché
                    val f = File(cacheDir, nombre).apply { writeBytes(bytes) }
                    uri = FileProvider.getUriForFile(this@MainActivity, "$packageName.archivos", f)
                    runOnUiThread {
                        startActivity(Intent.createChooser(
                            Intent(Intent.ACTION_SEND).setType(mime).putExtra(Intent.EXTRA_STREAM, uri)
                                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION), "Guardar o enviar"))
                    }
                    return
                }
                runOnUiThread {
                    Toast.makeText(this@MainActivity, "Guardado en Descargas/Garaje64", Toast.LENGTH_SHORT).show()
                    try {
                        startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(uri, mime)
                            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION))
                    } catch (e: ActivityNotFoundException) {
                        // sin app para abrirlo: queda guardado en Descargas
                    }
                }
            } catch (e: Exception) {
                runOnUiThread { Toast.makeText(this@MainActivity, "No se pudo guardar: ${e.message}", Toast.LENGTH_LONG).show() }
            }
        }
    }
}
